import { escapeHtml } from './ui.js';

const byId = id => document.getElementById(id);
const speeds = new Map();
const seconds = n => `${+n.toFixed(2)}초`;
const stamp = t => new Date(t * 1000).toLocaleString('ko-KR', {hour12:false});
const steps = new Map([
    ['analysis','원본 분석'], ['probe','원본 분석'], ['checking_source','원본 검사'],
    ['copy','MP4 무손실 변환'], ['remuxing','MP4 무손실 변환'], ['merge','MP4 병합'],
    ['verify','결과 분석'], ['video','영상 검사'], ['audio','음성 검사'], ['publish','결과 확정']
]);
const availability = new Map([['missing','기존 위치에 없음'],['different','다른 파일'],['unknown','확인 불가']]);

export function estimateStep(prev, next, now, expiry) {
    if (!prev?.progress_known || !next.progress_known ||
        ['attempt','started_at','part_index','phase','track','duration_seconds'].some(k=>prev[k]!==next[k])) return null;
    const dt = next.sampled_at - prev.sampled_at;
    const advance = next.processed_seconds - prev.processed_seconds;
    const left = next.duration_seconds - next.processed_seconds;
    if (![dt,advance,left].every(Number.isFinite) || dt<=0 || dt>=expiry || advance<=0 || left<=0 ||
        prev.processed_seconds<=0 || now-next.sampled_at>=expiry || now<next.sampled_at) return null;
    return Math.ceil(left * dt / advance);
}

export function sampleRates(channels) {
    const ids = new Set(channels.map(c=>c.recording_id));
    for (const id of speeds.keys()) if (!ids.has(id)) speeds.delete(id);
    for (const {recording_id:id,bytes_per_second:rate} of channels) {
        if (!id || !Number.isFinite(rate)) speeds.delete(id);
        else speeds.set(id,[...(speeds.get(id) || []).slice(-29),rate]);
    }
}

export function spark(id) {
    const values = speeds.get(id) || [];
    const max = Math.max(1,...values);
    const points = values.length<2 ? '' : values.map((v,i)=>`${100*i/(values.length-1)},${25-22*v/max}`).join(' ');
    return `<svg class="spark" viewBox="0 0 100 28" aria-hidden="true"><polyline points="${points}"/></svg>`;
}

function line(key,value) {
    return `<div class="work-pair"><span>${escapeHtml(key)}</span><b>${escapeHtml(String(value))}</b></div>`;
}

function timeline(timings) {
    const entries = [...steps].filter(([key])=>Number.isFinite(timings?.[key]));
    return entries.length ? `<ol class="step-list">${entries.map(([key,label])=>
        `<li>${line(label,seconds(timings[key]))}</li>`).join('')}</ol>` : '';
}

function partDetails(part,storageText) {
    const q = part.quality || {};
    const media = [q.height && `${q.height}p`,q.video_codec,q.audio_codec].filter(Boolean).join(' / ');
    let html = `<h4>${escapeHtml(part.filename)}</h4>`;
    if (availability.has(part.availability)) html += line('현재 파일',availability.get(part.availability));
    if (Number.isFinite(part.size_bytes)) html += line('기록된 크기',storageText(part.size_bytes));
    if (part.result) html += line('사본 검사',part.result==='ok'?'전체 검사 통과':part.result);
    if (media) html += line('화질 · 코덱',media);
    for (const [key,label] of [['video','영상'],['audio','음성']]) {
        const duration = q[`${key}_seconds`], packets = q[`${key}_packets`];
        const values = [Number.isFinite(duration) && seconds(duration),Number.isFinite(packets) &&
            `${packets.toLocaleString()} 패킷`].filter(Boolean);
        if (values.length) html += line(label,values.join(' · '));
    }
    if (Number.isFinite(q.duration_delta_ms)) html += line('영상·음성 길이 차이',`${q.duration_delta_ms} ms`);
    if (part.error_track) html += line('검사 오류',`${part.error_track==='audio'?'음성':'영상'} ${part.error_position || ''}`);
    return `<section class="part-details">${html}${timeline(part.timings)}</section>`;
}

export function detailHtml(row, label, recovery, storageText, live=false) {
    let html = live ? '' : `<h3>${escapeHtml(row.name)}</h3>`;
    if (row.state==='partial') html += line('녹화 결과','부분 녹화');
    else {
        if (row.capture_result==='ended') html+=line('녹화 결과','방송 종료 확인');
        if (row.capture_result==='stopped') html+=line('녹화 결과','녹화 중지');
        html+=line('검사 결과',label);
    }
    if (row.recovery_result==='joined_partial') html+=line('MP4 병합','완료 · 원본 보존');
    if (row.recovery_result==='needs_review') html+=line('복구','확인 필요 · 원본 보존');
    if (row.platform) html += line('플랫폼',row.platform);
    if (row.started_at) html += line('녹화 시작',stamp(row.started_at));
    html += line('녹화 종료',stamp(row.ended_at));
    if (row.started_at && row.ended_at>=row.started_at) html += line('녹화 경과',seconds(row.ended_at-row.started_at));
    if (!live && row.copy_total) html += line('개별 MP4',`${row.copy_done}/${row.copy_total} 생성 · 원본 보존`);
    if (row.copy_error) html += line('변환 확인',row.copy_error);
    if (row.next_at && row.copy_state==='waiting') html += line('다음 시도',stamp(row.next_at));
    html += `<p>${escapeHtml(recovery)}</p>`;
    return html + (row.parts || []).map(p=>partDetails(p,storageText)).join('');
}

export function liveHtml(job, label, meter, now, formatSeconds) {
    const name = String(job.path || '').split(/[/\\]/).pop();
    let html = `<h3>${escapeHtml(job.name || name)}</h3>`;
    if (job.part_index) html += line('개별 MP4',`${job.part_index}/${job.copy_total}`);
    html += line('현재 단계',label) + meter;
    if (job.started_at) html += line('처리 경과',formatSeconds(now-job.started_at));
    else if (job.queued_at && job.state==='queued') html += line('대기 시간',formatSeconds(now-job.queued_at));
    if (job.next_at>now) html += line('다음 시도',stamp(job.next_at));
    if (job.name) html += `<p>${escapeHtml(name)}</p>`;
    return html + timeline(job.timings);
}

export function historyQuery(fields,page) {
    const params = new URLSearchParams({page});
    for (const key of ['channel','state']) if (fields[key]) params.set(key,fields[key]);
    for (const key of ['start','end']) {
        if (!fields[key]) continue;
        const date = new Date(`${fields[key]}T00:00:00`);
        if (key==='end') date.setDate(date.getDate()+1);
        params.set(key,date.getTime()/1000);
    }
    return params;
}

let request = 0;
export function clearDashboard() {
    request++;
    speeds.clear();
    const dialog = byId('history-dialog');
    if (dialog?.open) dialog.close();
    byId('history-search')?.reset?.();
    for (const id of ['history-results','history-message','work-details','work-count']) byId(id)?.replaceChildren();
}

export function bindHistory(readList,label,details) {
    const dialog = byId('history-dialog');
    if (!dialog) return;
    const form = byId('history-search'), results = byId('history-results'), message = byId('history-message');
    const prev = byId('history-prev'), next = byId('history-next');
    let page = 1, filters;
    async function load(target) {
        const token = ++request;
        results.replaceChildren();
        message.textContent = '녹화 이력을 불러오는 중…';
        prev.disabled = next.disabled = true;
        try {
            const {data,total,limit} = await readList(`/records/history?${historyQuery(filters,target)}`,'data');
            if (token!==request || !dialog.open) return;
            page = target;
            message.textContent = total ? `총 ${total}건 · ${page} / ${Math.ceil(total/limit)}쪽 · 기기 시간 기준` : '조건에 맞는 녹화 이력이 없습니다.';
            results.innerHTML = data.map(row=>`<details><summary><strong>${escapeHtml(row.name)}</strong>
                <span>${escapeHtml(label(row))}</span> <time>${stamp(row.ended_at)}</time></summary>
                ${details(row)}</details>`).join('');
            prev.disabled = page<=1;
            next.disabled = page*limit>=total;
        } catch {
            if (token===request) message.textContent = '이력을 불러오지 못했습니다. 검색 조건을 확인하고 다시 시도하세요.';
        }
    }
    function search() {
        filters = Object.fromEntries(new FormData(form));
        load(1);
    }
    byId('open-history')?.addEventListener('click',()=>{dialog.showModal(); search();});
    form?.addEventListener('submit',e=>{e.preventDefault();search();});
    prev?.addEventListener('click',()=>load(page-1));
    next?.addEventListener('click',()=>load(page+1));
    dialog.addEventListener('close',()=>{request++;filters=null;results.replaceChildren();});
}
