import { CONFIG } from './config.js';
import { switchView, openModal, closeModal, syncViewFromHash } from './ui.js';
import {
    fetchChannels,
    fetchActiveJobs,
    submitManualRecord,
    submitChannel,
    deleteChannel,
    toggleChannelSchedule,
    updateChannelResolution,
    openScheduleEdit,
    saveScheduleEdit,
    startChannel,
    stopChannel,
    saveSystemConfig,
    saveCookieParser,
    openConfigModalWithData,
    fetchVodDownloads,
    fetchRemuxJobs,
    retryRemuxJob,
    retryAllRemuxJobs,
    fetchSummary
} from './api.js';
import { initWebSocket } from './ws.js';
import { setTheme } from './theme.js';

// 설정 모달 탭 전환 — aria-selected + roving tabindex + 패널 hidden 토글
function switchSettingsTab(tabName) {
    document.querySelectorAll('.settings-tab').forEach(btn => {
        const selected = btn.dataset.tab === tabName;
        btn.setAttribute('aria-selected', String(selected));
        btn.tabIndex = selected ? 0 : -1;
    });
    document.querySelectorAll('.settings-panel').forEach(panel => {
        panel.hidden = panel.id !== `settings-panel-${tabName}`;
    });
}

// 테마 기본값 세그먼트 버튼의 aria-pressed 동기화 (theme.js의 저장 키와 동일 값 기준)
function syncThemeSegButtons() {
    let mode = 'light';
    try {
        mode = localStorage.getItem('sr_theme') || 'light';
    } catch {
        // 비공개 모드 등 저장 불가 시 라이트 폴백 — theme.js 폴백과 동일
    }
    if (!['light', 'dark', 'system'].includes(mode)) mode = 'light';
    document.querySelectorAll('.seg-btn[data-theme-mode]').forEach(btn =>
        btn.setAttribute('aria-pressed', String(btn.dataset.themeMode === mode)));
}

// --- 동적 이벤트 리스너 등록 (신규 Event Delegation 방식) ---
function bindEvents() {
    console.log('[App] 전역 이벤트 위임 리스너 바인딩 중...');

    document.addEventListener('click', (e) => {
        // 1. 헤더 탭 내비게이션
        const navItem = e.target.closest('.nav-item[data-view]');
        if (navItem) {
            // 변경된 통합 대시보드 강제 렌더링 호출
            if (navItem.dataset.view === 'dashboard') {
                fetchActiveJobs();
            }
            return switchView(navItem.dataset.view);
        }

        // 2. 테마 즉시 전환 (기본값 정책은 설정 모달 소유)
        if (e.target.closest('#btn_theme_light')) return setTheme('light');
        if (e.target.closest('#btn_theme_dark')) return setTheme('dark');

        // 3. 모달 열기/닫기
        if (e.target.closest('#btn_open_config')) {
            openConfigModalWithData();
            return syncThemeSegButtons();
        }
        if (e.target.closest('#btn_close_config_modal')) return closeModal('configModal');
        if (e.target.closest('#btn_open_add_modal')) return openModal('addModal');
        if (e.target.closest('#btn_open_add_modal_dash')) return openModal('addModal');
        if (e.target.closest('#btn_close_add_modal')) return closeModal('addModal');
        if (e.target.closest('#btn_save_sched')) return saveScheduleEdit();
        if (e.target.closest('#btn_close_sched')) return closeModal('scheduleModal');

        // 4. 설정 모달 탭 · 테마 기본값 세그먼트
        const settingsTab = e.target.closest('.settings-tab[data-tab]');
        if (settingsTab) return switchSettingsTab(settingsTab.dataset.tab);

        const segBtn = e.target.closest('.seg-btn[data-theme-mode]');
        if (segBtn) {
            setTheme(segBtn.dataset.themeMode);
            return syncThemeSegButtons();
        }

        // 5. 주요 액션 버튼
        if (e.target.closest('#btn_manual_record')) return submitManualRecord();
        if (e.target.closest('#btn_submit_channel')) return submitChannel();
        if (e.target.closest('#btn_save_cookie')) return saveCookieParser();
        if (e.target.closest('#btn_save_system_config')) return saveSystemConfig();

        // 6. 동적 렌더링된 채널 목록 버튼 (api.js에서 주입)
        const startBtn = e.target.closest('[data-action="start-channel"]');
        if (startBtn) return startChannel(startBtn.dataset.id);

        const stopBtn = e.target.closest('[data-action="stop-channel"]');
        if (stopBtn) return stopChannel(stopBtn.dataset.id);

        const deleteBtn = e.target.closest('[data-action="delete-channel"]');
        if (deleteBtn) return deleteChannel(deleteBtn.dataset.id);

        const scheduleBtn = e.target.closest('[data-action="toggle-schedule"]');
        if (scheduleBtn) return toggleChannelSchedule(scheduleBtn.dataset.id, scheduleBtn.dataset.next === 'true');

        const editSchedBtn = e.target.closest('[data-action="edit-schedule"]');
        if (editSchedBtn) {
            return openScheduleEdit({
                id: editSchedBtn.dataset.id,
                scheduled_check: editSchedBtn.dataset.scheduled === 'true',
                check_interval_minutes: parseInt(editSchedBtn.dataset.interval, 10),
                duration_seconds: parseInt(editSchedBtn.dataset.duration, 10)
            });
        }

        // 7. 작업 섹션 — 개별/전체 재시도 (api.js에서 주입)
        const retryJobBtn = e.target.closest('[data-action="retry-job"]');
        if (retryJobBtn) return retryRemuxJob(retryJobBtn.dataset.path);

        if (e.target.closest('#btn_retry_all_jobs')) return retryAllRemuxJobs();
    });

    // 채널 목록 화질 변경 (api.js에서 주입되는 select)
    document.addEventListener('change', (e) => {
        const sel = e.target.closest?.('.ch-resolution');
        if (sel) return updateChannelResolution(sel.dataset.id, sel.value);
    });

    // 설정 탭 키보드 내비게이션 (tablist 관례: 좌우 화살표 + Home/End로 첫/마지막 탭)
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight' && e.key !== 'Home' && e.key !== 'End')
            return;
        const tab = e.target.closest?.('.settings-tab');
        if (!tab) return;
        const tabs = [...document.querySelectorAll('.settings-tab')];
        const idx = tabs.indexOf(tab);
        const next =
            e.key === 'Home' ? tabs[0]
            : e.key === 'End' ? tabs[tabs.length - 1]
            : tabs[(idx + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length];
        switchSettingsTab(next.dataset.tab);
        next.focus();
        e.preventDefault();
    });
}


// --- 앱 초기화 실행 ---
const initApp = async () => {
    console.log('[App] 초기화 시작...');
    bindEvents();

    try {
        await fetchChannels();
        // [추가됨] 페이지 새로고침(F5) 시 60초를 기다리지 않고 현재 녹화 현황을 즉시 불러옵니다.
        await fetchActiveJobs();
    } catch (e) {
        console.error('[App] 초기 데이터 로드 실패:', e);
    }

    // 요약 카드 (디스크·녹화·채널·VOD) — 즉시 1회 + 30초 주기 갱신
    fetchSummary();
    setInterval(fetchSummary, 30000);

    // 이후에는 지정된 시간(10초, 60초)마다 주기적으로 업데이트합니다.
    setInterval(fetchChannels, CONFIG.POLLING_INTERVAL_CHANNELS);
    setInterval(fetchActiveJobs, CONFIG.POLLING_INTERVAL_JOBS);

    // URL 해시로 뷰 복원 (#scheduled 직접 진입 지원)
    syncViewFromHash();

    try {
        initWebSocket();
    } catch (e) {
        console.error('[App] WebSocket 초기화 실패:', e);
    }
};

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => initApp());
} else {
    initApp();
}

// 초기 폴링 kick — 모듈 스크립트는 파싱 완료 후 실행되므로 readyState 분기 밖에서 1회 호출
// (활성 항목 있으면 고주기 폴링, 없으면 30초 idle 슬로우 폴링)
fetchVodDownloads();
fetchRemuxJobs();