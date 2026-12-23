import { CONFIG } from './config.js';
import { showToast, escapeHtml, switchView, closeModal, openModal } from './ui.js';

const RESOLUTIONS = ['best', '1080p60', '1080p', '720p60', '720p', '480p', 'worst'];

/**
 * API 키 저장·조회 및 X-API-Key 헤더 자동 부착 fetch 래퍼.
 * 401 수신 시 키를 재입력받아 1회 재시도한다(ADR-006 대응).
 */
const getApiKey = () => localStorage.getItem('sr2_api_key') || '';

let authErrorShown = false;

export async function apiFetch(path, { promptForKey = true, ...options } = {}) {
    const res = await fetch(path, {
        ...options,
        headers: { ...(options.headers || {}), 'X-API-Key': getApiKey() }
    });
    if (res.status === 401 && promptForKey) {
        const key = prompt('API Key를 입력하세요:');
        if (key !== null && key.trim()) {
            localStorage.setItem('sr2_api_key', key.trim());
            const retry = await apiFetch(path, { ...options, promptForKey: false });
            if (retry.status === 401 && !authErrorShown) {
                authErrorShown = true;
                showToast('API 키가 올바르지 않습니다. 관리자에게 문의하세요.', 'error');
            }
            return retry;
        }
        if (!authErrorShown) {
            authErrorShown = true;
            showToast('API 키가 필요합니다. 키를 입력해야 대시보드가 동작합니다.', 'error');
        }
    }
    return res;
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

export async function fetchChannels() {
    const seq = ++_pollSeq.channels;
    // 화질 select 조작 중 10초 폴링 재렌더로 드롭다운이 닫히는 것 방지
    if (document.activeElement?.classList.contains('ch-resolution')) return;
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channels`);
        const data = await res.json();
        if (seq !== _pollSeq.channels) return; // 느린 이전 응답 폐기(검수 I11)
        // 대시보드 + 예약 뷰 양쪽 tbody에 동일 렌더링 (없는 쪽은 건너뜀)
        const tbodies = ['channelTbody', 'channelTbodyScheduled']
            .map(id => document.getElementById(id))
            .filter(Boolean);
        if (tbodies.length === 0) return;
        tbodies.forEach(tb => (tb.innerHTML = ''));

        data.data.forEach(ch => {
            const tr = document.createElement('tr');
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
                    <button class="btn" style="color:var(--text-secondary); border-color:var(--glass-border); margin-right:4px;" data-action="stop-channel" data-id="${escapeHtml(ch.id)}"><svg class="icon" aria-hidden="true"><use href="#i-x"/></svg> 중지</button>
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
            tbodies.forEach(tb => tb.appendChild(tr.cloneNode(true)));
        });
    } catch (e) {
        console.error("채널 목록 불러오기 실패:", e);
    }
}

const inspectionLabels = new Map([
    ['ok', '정상'], ['pending', '검사 대기'], ['checking', '검사 중'],
    ['partial', '부분 녹화'], ['damaged', '손상'], ['failed', '검사 실패']
]);

function storageText(bytes) {
    if (!Number.isFinite(bytes)) return '—';
    const unit = bytes >= 1e9 ? 3 : bytes >= 1e6 ? 2 : bytes >= 1e3 ? 1 : 0;
    return `${+(bytes / 1000 ** unit).toFixed(2)} ${['B', 'KB', 'MB', 'GB'][unit]}`;
}

function recoveryText(job) {
    if (!Number.isInteger(job.reconnects)) return '재연결 정보 없음';
    const seconds = n => Number.isFinite(n) ? `${+n.toFixed(2)}초` : '미상';
    return `재연결 ${job.reconnects}회 · 누락 ${seconds(job.missing_seconds)} · 복구 ${seconds(job.recovered_seconds)} · 미복구 ${seconds(job.remaining_seconds)}`;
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
    const items = (rows ?? []).slice(0, 10).map(row => {
        const item = document.createElement('li');
        const name = document.createElement('strong');
        const time = document.createElement('time');
        const state = document.createElement('b');
        const detail = document.createElement('span');
        name.textContent = row.name;
        const end = new Date(row.ended_at * 1000);
        time.dateTime = end.toISOString();
        time.textContent = end.toLocaleString('ko-KR', {
            month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
        });
        state.textContent = inspectionLabels.get(row.state) ?? '미확인';
        state.dataset.result = row.state;
        detail.textContent = recoveryText(row);
        item.append(name, state, time, detail);
        return item;
    });
    if (!items.length) {
        const empty = document.createElement('li');
        empty.textContent = rows ? '아직 종료된 녹화가 없습니다.' : '검사 결과를 확인할 수 없습니다.';
        items.push(empty);
    }
    list.replaceChildren(...items);
}

export async function fetchActiveJobs() {
    const seq = ++_pollSeq.jobs;
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/records/active`);
        const data = await res.json();
        if (seq !== _pollSeq.jobs) return; // 느린 이전 응답 폐기(검수 I11)
        const tbody = document.getElementById('activeJobsTbody');
        if (!tbody) return;
        if (!res.ok || !Array.isArray(data.data)) throw new Error('녹화 현황 조회 실패');
        _setText('recordingNotice', '');
        renderHistory(data.recent, data.disk_seconds);
        const focused = tbody.contains(document.activeElement) ? document.activeElement.dataset.id : null;
        tbody.innerHTML = '';

        const activeChannels = data.data;

        if (activeChannels.length === 0) {
            tbody.innerHTML = `<tr><td colspan="5" style="text-align:center; padding: 20px; color:var(--text-secondary);">진행 중인 녹화가 없습니다. 위 입력창에 URL을 붙여넣어 바로 시작할 수 있습니다.</td></tr>`;
            return;
        }

        activeChannels.forEach(ch => {
            const tr = document.createElement('tr');
            let elapsed = '';
            if (ch.started_at) {
                const diffMs = new Date() - new Date(ch.started_at);
                const hours = Math.floor(diffMs / 3600000);
                const mins = Math.floor((diffMs % 3600000) / 60000);
                const secs = Math.floor(diffMs / 1000) % 60;
                if (diffMs >= 0) elapsed = [hours, mins, secs].map(n => String(n).padStart(2, '0')).join(':');
            }

            const badgeLabel = ch.record_type === 'manual' ?
                '<span class="status-badge" style="background-color: var(--accent); color: black;">수동</span>' :
                '<span class="status-badge" style="background-color: #238636; color: white;">예약</span>';

            tr.innerHTML = `
                <td><span class="platform-name">${escapeHtml(ch.platform).toUpperCase()}</span> ${badgeLabel}</td>
                <td><strong>${escapeHtml(ch.name)}</strong></td>
                <td>${escapeHtml(ch.title) || '<span style="color:var(--text-secondary)">제목 없음</span>'}</td>
                <td>${escapeHtml(ch.category) || '<span style="color:var(--text-secondary)">-</span>'}</td>
                <td>
                    <span class="tally-dot" aria-hidden="true"></span> 녹화 중
                    <span style="color:var(--text-secondary); font-size:0.85em; margin-left:6px;">${elapsed}</span>
                    <button class="btn" style="color:var(--danger); border-color:rgba(218,54,51,0.5); margin-left:8px; padding:3px 8px; font-size:0.8em;" data-action="stop-channel" data-id="${escapeHtml(ch.id)}"><svg class="icon" aria-hidden="true"><use href="#i-x"/></svg> 중지</button>
                </td>
            `;
            const rate = Number.isFinite(ch.bytes_per_second) ? `${storageText(ch.bytes_per_second)}/s` : '—';
            const details = document.createElement('div');
            details.className = 'recording-metrics';
            details.textContent = `저장 속도 ${rate} · 현재 파일 ${storageText(ch.size_bytes)} · ${recoveryText(ch)}`;
            tr.cells[4].append(details);
            tbody.appendChild(tr);
            if (focused === ch.id) tr.querySelector('button').focus({ preventScroll: true });
        });
    } catch (e) {
        if (seq !== _pollSeq.jobs) return;
        _setText('recordingNotice', '녹화 현황을 갱신하지 못했습니다. 마지막 조회 결과입니다.');
        _setText('diskEstimate', '예상 녹화 가능 —');
        console.error("Active Jobs 갱신 실패:", e);
    }
}

export async function submitManualRecord() {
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
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ url: ch_id })
            });
            if (res.ok) {
                showToast('다시보기 다운로드를 요청했습니다.', 'success');
                document.getElementById('manual_url_input').value = '';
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
        document.getElementById('manual_url_input').value = '';
        fetchActiveJobs();
        switchView('dashboard');
    } catch (e) {
        showToast('서버 처리 중 에러 발생: ' + e.message, 'error');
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


export async function updateChannelResolution(channel_id, resolution) {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channels/${channel_id}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ resolution })
        });
        if (res.ok) {
            showToast('화질 설정이 변경되었습니다.', 'success');
            fetchChannels();
        } else {
            showToast('화질 설정 변경 실패', 'error');
        }
    } catch (e) {
        showToast('서버 접속 에러: ' + e.message, 'error');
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

export async function startChannel(channel_id) {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channel/${channel_id}/start`, { method: 'POST' });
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
        showToast('서버 호출 에러: ' + e.message, 'error');
    }
}

export async function stopChannel(channel_id) {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/channel/${channel_id}/stop`, { method: 'POST' });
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
            fetchChannels();
            fetchActiveJobs();
        } else {
            showToast('정지 실패', 'error');
        }
    } catch (e) {
        showToast('서버 에러', 'error');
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
const _pollTimers = {
    vod: { id: null, intervalMs: 0 },
    remux: { id: null, intervalMs: 0 }
};

// idle(대상 없음) 슬로우 폴링 주기 — 완전 정지 대신 30초마다 1회 조회해 신규 작업 시작을 감지
const IDLE_POLL_INTERVAL_MS = 30000;

function _setPollingTimer(key, fn, intervalMs) {
    const timer = _pollTimers[key];
    if (timer.intervalMs === intervalMs) return;
    if (timer.id) clearInterval(timer.id);
    timer.id = setInterval(fn, intervalMs);
    timer.intervalMs = intervalMs;
}

export async function fetchVodDownloads() {
    const seq = ++_pollSeq.vod;
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/vod/downloads`);
        if (!res.ok) {
            _setPollingTimer('vod', fetchVodDownloads, IDLE_POLL_INTERVAL_MS);
            return;
        }
        const data = await res.json();
        if (seq !== _pollSeq.vod) return; // 느린 이전 응답 폐기(검수 I11)

        const section = document.getElementById('vod-downloads-section');
        const list = document.getElementById('vod-downloads-list');
        if (!section || !list) return;

        const downloads = data.downloads || [];

        if (downloads.length === 0) {
            section.style.display = 'none';
            _setPollingTimer('vod', fetchVodDownloads, IDLE_POLL_INTERVAL_MS);
            return;
        }

        section.style.display = 'block';
        list.innerHTML = downloads.map(dl => _renderVodCard(dl)).join('');

        const hasActive = downloads.some(d => d.status === 'downloading' || d.status === 'merging');
        _setPollingTimer('vod', fetchVodDownloads, hasActive ? 3000 : IDLE_POLL_INTERVAL_MS);
    } catch (e) {
        // 조용히 실패 — idle 주기로 폴링 유지 (첫 조회 실패로 폴러가 죽지 않게 한다)
        _setPollingTimer('vod', fetchVodDownloads, IDLE_POLL_INTERVAL_MS);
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

let _lastFailedPaths = []; // 전체 재시도 대상 — 마지막 조회의 실패 경로 스냅샷

export async function fetchRemuxJobs() {
    try {
        const res = await apiFetch(`${CONFIG.API_BASE}/remux/status`);
        if (!res.ok) {
            _setPollingTimer('remux', fetchRemuxJobs, IDLE_POLL_INTERVAL_MS);
            return;
        }
        const data = await res.json();

        const section = document.getElementById('work-jobs-section');
        const list = document.getElementById('work-jobs-list');
        if (!section || !list) return;

        const jobs = data.jobs || [];
        const failures = data.remuxer_failures || [];

        if (jobs.length === 0 && failures.length === 0) {
            _lastFailedPaths = [];
            section.hidden = true;
            _setPollingTimer('remux', fetchRemuxJobs, IDLE_POLL_INTERVAL_MS);
            return;
        }

        // 실패 경로 스냅샷 — 앱 내부 실패 잡 + remuxer 실패 모두 전체 재시도 대상
        const failedJobPaths = jobs.filter(j => j.state === 'failed').map(j => j.path).filter(Boolean);
        _lastFailedPaths = [...new Set([...failedJobPaths, ...failures.map(f => f.path).filter(Boolean)])];
        section.hidden = false;
        list.innerHTML = jobs.map(_renderJobRow).join('') + failures.map(_renderFailureRow).join('');

        const retryAllBtn = document.getElementById('btn_retry_all_jobs');
        if (retryAllBtn) retryAllBtn.disabled = _lastFailedPaths.length === 0;

        // 활성 잡(실행 중·remuxer 변환/대기) 또는 실패 건이 있으면 5초, 없으면 30초 idle 슬로우 폴링
        const hasActive = jobs.some(j => ['running', 'remuxing', 'queued'].includes(j.state)) || failures.length > 0;
        _setPollingTimer('remux', fetchRemuxJobs, hasActive ? 5000 : IDLE_POLL_INTERVAL_MS);
    } catch (e) {
        // 조용히 실패 — idle 주기로 폴링 유지 (첫 조회 실패로 폴러가 죽지 않게 한다)
        _setPollingTimer('remux', fetchRemuxJobs, IDLE_POLL_INTERVAL_MS);
    }
}

// 백엔드 kind 표기 병합: 내부 잡은 remux/conversion, 외부 remuxer 실패는 remuxer
const _REMUX_KIND_LABELS = {
    transcode: '변환', conversion: '변환',
    merge: '병합', remux: '병합',
    remuxer: 'remuxer'
};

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

function _renderJobRow(job) {
    const meta = _REMUX_STATE_META[job.state] || { text: escapeHtml(job.state), color: 'var(--sub)' };
    const name = escapeHtml(_basename(job.path));
    const isRunning = job.state === 'running' || job.state === 'remuxing';
    const percent = Number(job.percent) || 0;

    const barHtml = isRunning ? `
            <div style="background:var(--rule); border-radius:4px; height:6px; overflow:hidden;">
                <div style="width:${Math.min(percent, 100)}%; height:100%; background:var(--info); border-radius:4px; transition:width 0.3s;"></div>
            </div>
            <div style="margin-top:6px; font-size:12px; color:var(--sub);">${percent.toFixed(1)}%</div>` : '';

    const detailHtml = !isRunning && job.detail
        ? `<div style="margin-top:6px; font-size:12px; color:var(--sub);">${escapeHtml(String(job.detail).slice(0, 80))}</div>` : '';

    // 실패한 앱 내부 잡도 remuxer 실패와 동일한 위임 패턴으로 개별 재시도 제공
    const retryHtml = job.state === 'failed'
        ? `<div style="margin-top:8px; text-align:right;">
               <button type="button" class="btn" data-action="retry-job" data-path="${escapeHtml(job.path)}"
                   aria-label="${name} 재시도">재시도</button>
           </div>`
        : '';

    return `
        <div class="vod-dl-card" style="margin-bottom:10px; padding:12px; border-radius:8px; background:var(--bg);">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:6px;">
                <span style="font-size:14px; font-weight:500;">${_kindBadge(job.kind)}${name}</span>
                <span style="font-size:12px; color:${meta.color};">${meta.text}</span>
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

export async function fetchSummary() {
    const [health, jobs, channels, vod] = await Promise.allSettled([
        fetch(`${CONFIG.API_BASE}/health`).then(r => r.json()),
        apiFetch(`${CONFIG.API_BASE}/records/active`).then(r => r.json()),
        apiFetch(`${CONFIG.API_BASE}/channels`).then(r => r.json()),
        apiFetch(`${CONFIG.API_BASE}/vod/downloads`).then(r => r.json())
    ]);

    // 녹화 중
    if (jobs.status === 'fulfilled' && Array.isArray(jobs.value?.data)) {
        const count = jobs.value.data.length;
        _setText('stat-recording-value', String(count));
        _setText('stat-recording-sub', count > 0 ? '백그라운드 녹화 진행 중' : '대기 없음');
        const dot = document.getElementById('stat-recording-dot');
        if (dot) dot.hidden = count === 0;
    } else {
        _setText('stat-recording-value', '–');
        _setText('stat-recording-sub', '조회 실패');
    }

    // 등록 채널
    if (channels.status === 'fulfilled' && Array.isArray(channels.value?.data)) {
        const list = channels.value.data;
        const scheduled = list.filter(ch => ch.is_active !== false && ch.scheduled_check).length;
        _setText('stat-channels-value', String(list.length));
        _setText('stat-channels-sub', scheduled > 0 ? `예약 감시 ${scheduled}개` : '예약 감시 없음');
    } else {
        _setText('stat-channels-value', '–');
        _setText('stat-channels-sub', '조회 실패');
    }

    // VOD 다운로드
    if (vod.status === 'fulfilled' && Array.isArray(vod.value?.downloads)) {
        const active = vod.value.downloads.filter(d => d.status === 'downloading').length;
        _setText('stat-vod-value', String(active));
        _setText('stat-vod-sub', active > 0 ? '다운로드 진행 중' : '대기 없음');
    } else {
        _setText('stat-vod-value', '–');
        _setText('stat-vod-sub', '조회 실패');
    }

    // 디스크
    if (health.status === 'fulfilled' && health.value?.components?.disk) {
        const disk = health.value.components.disk;
        if (typeof disk.percent_used === 'number') {
            _renderDisk(disk.percent_used, disk.free_gb ?? 0, disk.total_gb ?? 0,
                disk.recording_space, disk.status);
        } else {
            _setText('stat-disk-value', '–');
            _setText('stat-disk-sub', '디스크 정보 없음');
        }
    } else {
        _setText('stat-disk-value', '–');
        _setText('stat-disk-sub', '조회 실패');
    }
}
