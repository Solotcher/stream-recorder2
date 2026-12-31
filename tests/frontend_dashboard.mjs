// 독립된 가짜 응답으로 실제 초기화 모듈의 요청 순서를 검증한다.
import assert from 'node:assert/strict';

const tick = () => new Promise(resolve => setImmediate(resolve));
const nodes = new Map();
function node() {
    return {
        dataset: {}, style: {}, children: [], classList: {add(){}, remove(){}, contains: () => false},
        addEventListener(){}, setAttribute(){}, removeAttribute(){}, contains: () => false,
        querySelector: () => null, querySelectorAll: () => [], replaceChildren(){},
        append(){}, appendChild(){}, remove(){}, textContent: '', innerHTML: ''
    };
}
function el(id) {
    if (!nodes.has(id)) nodes.set(id, node());
    return nodes.get(id);
}
globalThis.window = globalThis;
globalThis.matchMedia = () => node();
globalThis.addEventListener = () => {};
globalThis.document = {...node(), getElementById: el, createElement: node, createTextNode: node, documentElement: node()};
globalThis.localStorage = {getItem: () => 'test-only'};
globalThis.location = {hash: '', protocol: 'http:', host: 'test.invalid'};
globalThis.WebSocket = class {};
globalThis.setInterval = () => 1;
const calls = [];
const channels = Promise.withResolvers();
const response = data => ({ok: true, status: 200, json: async () => data});
globalThis.fetch = async url => {
    calls.push(url);
    if (url === '/api/channels') await channels.promise;
    return response({ticket:'test', data:[], recent:[], jobs:[], downloads:[], components:{}});
};
await import('../frontend/script.js');
await tick();
const independent = calls.includes('/api/records/active') && calls.includes('/api/ws-ticket');
const count = el('stat-recording-value').textContent;
channels.resolve();
await tick();
console.log('초기 요청:', calls.join(' '));
assert.ok(independent, '예약 조회 중에도 녹화 목록과 실시간 연결 시작');
assert.equal(count, '0', '예약 응답 전 녹화 수 표시');
for (const url of ['/api/channels','/api/records/active','/api/vod/downloads']) {
    assert.equal(calls.filter(path => path === url).length, 1, url);
}
const api = await import('../frontend/api.js');
const { estimateStep, historyQuery } = await import('../frontend/dashboard.js');
const sample = {phase:'checking_output', track:'video', attempt:1, part_index:1,
    progress_known:true, sampled_at:10, processed_seconds:20, duration_seconds:120};
const second = {...sample,sampled_at:12,processed_seconds:30};
assert.equal(estimateStep(sample,second,13,9),18);
for (const change of [{track:'audio'},{attempt:2},{phase:'checking_source'},{part_index:2},
    {processed_seconds:20},{sampled_at:9},{progress_known:false}]) {
    assert.equal(estimateStep(sample,{...second,...change},13,9),null);
}
assert.equal(estimateStep(sample,second,22,9),null);
const query = historyQuery({channel:'채널 &',start:'2026-01-01',end:'2026-01-01',state:'partial'},2);
assert.equal(query.get('channel'),'채널 &');
assert.equal(+query.get('end'),new Date(2026,0,2).getTime()/1000);
assert.equal(query.get('page'),'2');
let stopUrl;
globalThis.fetch = async url => {
    if (url.includes('/stop')) stopUrl=url;
    return response({status:'stop_requested',data:[],recent:[]});
};
await api.stopChannel('demo','run1');
assert.equal(stopUrl,'/api/channel/demo/stop?recording_id=run1');
await tick();
let starts = 0;
const start = Promise.withResolvers();
globalThis.fetch = async url => {
    if (url.endsWith('/start')) { starts++; await start.promise; }
    return response({data:[],recent:[]});
};
const a = api.startChannel('example');
const b = api.startChannel('example');
start.resolve();
await Promise.all([a,b]);
assert.equal(starts,1,'두 번 눌러도 녹화 명령은 한 번');
await tick();
const oldCount = el('stat-recording-value').textContent;
globalThis.fetch = async () => ({ok:false,status:503});
await api.fetchActiveJobs();
assert.equal(el('stat-recording-value').textContent,oldCount);
let reads = 0;
const blocked = Promise.withResolvers();
globalThis.fetch = async () => {
    reads++;
    await blocked.promise;
    return response({data:[],recent:[]});
};
const burst = Array.from({length:20}, () => api.fetchActiveJobs());
assert.equal(reads,1);
blocked.resolve();
await Promise.all(burst);
assert.equal(reads,2);
document.hidden = true;
await api.fetchActiveJobs();
assert.equal(reads,2);
document.hidden = false;
const work = el('work-jobs-list');
const job = {kind:'integrity',path:'sample.mp4',state:'running',percent:0};
let result = {jobs:[job],remuxer_failures:[]};
globalThis.fetch = async () => response(result);
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/검사 대기 또는 진행 중/);
assert.doesNotMatch(work.innerHTML,/0\.0%/);
Object.assign(job,{phase:'basic_check',progress_known:true,percent:45});
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/기본 검사 중/);
assert.doesNotMatch(work.innerHTML,/<progress|45\.0%/);
Object.assign(job,{phase:'basic_ok',state:'completed'});
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/기본 검사 통과/);
assert.match(work.innerHTML,/원본 보존 · 업로드 보류/);
assert.doesNotMatch(work.innerHTML,/무결성/);
assert.equal(el('stat-work-value').textContent,'0');
Object.assign(job,{phase:'basic_check',state:'failed'});
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/기본 검사 실패/);
assert.doesNotMatch(work.innerHTML,/retry-job/);
assert.equal(el('btn_retry_all_jobs').disabled,true);
Object.assign(job,{phase:'waiting_check',state:'running',progress_known:false,percent:0});
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/검사 대기 중/);
job.phase='checking_output';
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/무결성 검사 중/);
result.server_time = 100;
Object.assign(job, {track:'video', track_index:1, track_count:2, processed_seconds:2310,
    duration_seconds:6000, sampled_at:99, progress_known:true, percent:38.5});
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/영상 1\/2/);
assert.match(work.innerHTML,/약 38\.5%/);
assert.match(work.innerHTML,/00:38:30 \/ 01:40:00/);
result.server_time = 108;
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/진행 정보 갱신 지연/);
assert.doesNotMatch(work.innerHTML,/<progress|38\.5%/);
Object.assign(job, {track:'audio', track_index:2, sampled_at:108, progress_known:false,
    percent:0, duration_seconds:null});
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/오디오 2\/2/);
assert.doesNotMatch(work.innerHTML,/<progress|0\.0%|38\.5%/);
Object.assign(job, {track:'video', track_index:1, track_count:1, phase:'checking_source'});
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/원본 검사 중/);
assert.match(work.innerHTML,/영상 1\/1/);
assert.doesNotMatch(work.innerHTML,/오디오/);
job.phase = 'waiting_check';
await api.fetchRemuxJobs();
assert.doesNotMatch(work.innerHTML,/영상 1\/1|<progress/);
result = {jobs:[],remuxer_failures:[{path:'demo.ts',failure_id:'a',version:'v'}],sources_ok:{app_jobs:false}};
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/data-action="dismiss-failure"/);
assert.equal(el('dismiss-failures').disabled,true);
result.sources_ok.app_jobs=true;
await api.fetchRemuxJobs();
assert.equal(el('dismiss-failures').disabled,false);
result.remuxer_failures=Array.from({length:501},(_,i)=>({failure_id:String(i),version:'v',path:`${i}.ts`}));
await api.fetchRemuxJobs();
let batches=0, notice='';
const previousCreate=document.createElement;
document.createElement=()=>({...node(),appendChild(child){if(child.textContent) notice=child.textContent;}});
globalThis.confirm=()=>true;
globalThis.fetch=async url=>url.endsWith('/dismiss') ?
    (++batches===1 ? response({dismissed:500,skipped:0,errors:0}) : {ok:false,status:503}) : response(result);
await api.dismissFailures();
assert.equal(batches,2);
assert.match(notice,/정리 500건.*미확인 1건/);
document.createElement=previousCreate;
globalThis.fetch=async()=>response(result);
result = {jobs:[],remuxer_failures:[],sources_ok:{app_jobs:false}};
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/상태 확인 필요/);
result = {jobs:[{...job,state:'completed'}],remuxer_failures:[]};
await api.fetchRemuxJobs();
assert.doesNotMatch(work.innerHTML,/sample\.mp4/);
assert.equal(el('stat-work-value').textContent,'0');
result = {jobs:[{kind:'remuxer', state:'remuxing', phase:'remuxing', path:'a.ts', progress_known:true,percent:44}]};
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/약 44\.0%/);
result = {jobs:[]};
await api.fetchRemuxJobs();
assert.match(work.innerHTML,/상태 확인 중/);
let key='old';
localStorage.getItem = () => key;
localStorage.setItem = (_, value) => { key = value; };
globalThis.prompt = () => 'new';
let posts = 0;
globalThis.fetch = async () => {posts++; return {ok:false,status:401};};
await api.apiFetch('/start',{method:'POST'});
assert.equal(posts,1);
const late = Promise.withResolvers();
const retryStarted = Promise.withResolvers();
const keys = ['invalid', 'valid'];
globalThis.prompt = () => keys.shift();
globalThis.fetch = async (path, options) => {
    const sent = options.headers['X-API-Key'];
    if (sent === 'valid') return response({data:[]});
    if (path === '/slow' && sent === 'invalid') {
        retryStarted.resolve();
        return late.promise;
    }
    return {ok:false,status:401};
};
const slow = api.apiFetch('/slow');
await retryStarted.promise;
assert.ok((await api.apiFetch('/fast')).ok);
late.resolve({ok:false,status:401});
await slow;
assert.equal(api.needsAuthentication(),false,'과거 401은 새 인증을 취소하지 않는다');
assert.equal(key,'valid');
let prompts = 0;
globalThis.prompt = () => { prompts++; return null; };
globalThis.fetch = async () => ({ok:false,status:401});
await Promise.all([api.apiFetch('/one'),api.apiFetch('/two')]);
assert.equal(prompts,1);
