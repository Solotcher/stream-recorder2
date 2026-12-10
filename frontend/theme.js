// 테마 시스템 — 라이트 기본, 다크 변형 (배차표 팔레트)
// localStorage 접근은 모두 try/catch로 감싸 비공개 모드 등 예외 시 조용히 라이트 폴백.

const THEME_KEY = 'sr_theme';
const MODES = ['light', 'dark', 'system'];
const systemDark = window.matchMedia('(prefers-color-scheme: dark)');

let currentMode = 'light';
let systemListenerRegistered = false;

function readStoredMode() {
    try {
        const mode = localStorage.getItem(THEME_KEY);
        return MODES.includes(mode) ? mode : 'light';
    } catch {
        return 'light';
    }
}

function resolveTheme(mode) {
    if (mode === 'system') return systemDark.matches ? 'dark' : 'light';
    return mode;
}

const THEME_BG = { light: '#f6f7f9', dark: '#15181e' };

function applyTheme(mode) {
    const resolved = resolveTheme(mode);
    document.documentElement.dataset.theme = resolved;
    // 모바일 브라우저 크롬 색상도 테마를 따라간다 (deferred #1)
    try {
        const meta = document.querySelector('meta[name="theme-color"]');
        if (meta) meta.setAttribute('content', THEME_BG[resolved] || '#f6f7f9');
    } catch {}
}

export function initTheme() {
    currentMode = readStoredMode();
    applyTheme(currentMode);
    // system 모드인 동안 OS 테마 변경을 따라감 — 중복 등록 방지(1회만)
    if (!systemListenerRegistered) {
        systemListenerRegistered = true;
        systemDark.addEventListener('change', () => {
            if (currentMode === 'system') applyTheme(currentMode);
        });
    }
}

export function setTheme(mode) {
    if (!MODES.includes(mode)) mode = 'light';
    currentMode = mode;
    try {
        localStorage.setItem(THEME_KEY, mode);
    } catch {
        // 저장 불가(비공개 모드 등) — 적용만 하고 조용히 무시
    }
    applyTheme(mode);
}

export function getTheme() {
    return resolveTheme(currentMode);
}

// 모듈 임포트 시점에 즉시 적용 (다크 저장값 플래시 방지)
initTheme();
