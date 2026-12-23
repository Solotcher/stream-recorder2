import { CONFIG } from './config.js';

// XSS 방지를 위한 HTML 이스케이프 유틸리티
export function escapeHtml(str) {
    if (!str) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// 토스트 알림 함수
export function showToast(message, type = 'success') {
    const container = document.getElementById('toast-container');
    if (!container) return;

    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    
    const iconSpan = document.createElement('span');
    iconSpan.className = 'toast-icon';
    iconSpan.textContent = type === 'info' ? '진행' : type === 'success' ? '완료' : '실패';
    toast.appendChild(iconSpan);
    toast.appendChild(document.createTextNode(' '));
    const msgSpan = document.createElement('span');
    msgSpan.textContent = message;
    toast.appendChild(msgSpan);
    
    container.appendChild(toast);
    
    setTimeout(() => toast.classList.add('show'), CONFIG.TOAST_SHOW_DELAY);
    setTimeout(() => {
        toast.classList.remove('show');
        setTimeout(() => toast.remove(), CONFIG.TOAST_HIDE_DELAY);
    }, CONFIG.TOAST_DURATION);
}

// View 전환 (SPA 라우팅 + 해시 딥링크)
function applyView(viewId, onSwitchCb = null) {
    const view = document.getElementById(`view-${viewId}`);
    if (!view) return; // 알 수 없는 해시 → 현재 뷰 유지

    // 모든 뷰와 메뉴 아이템의 active 클래스 제거
    document.querySelectorAll('.view-content').forEach(el => el.classList.remove('active'));
    document.querySelectorAll('.nav-item').forEach(el => {
        el.classList.remove('active');
        el.removeAttribute('aria-current');
    });

    view.classList.add('active');

    const activeNavItem = document.querySelector(`.nav-item[data-view="${viewId}"]`);
    if (activeNavItem) {
        activeNavItem.classList.add('active');
        activeNavItem.setAttribute('aria-current', 'page');
    }

    if (onSwitchCb) onSwitchCb(viewId);
}

export function switchView(viewId, onSwitchCb = null) {
    if (location.hash.slice(1) !== viewId) {
        location.hash = viewId; // hashchange 리스너가 applyView 실행 — 뒤로가기 지원
    } else {
        applyView(viewId, onSwitchCb);
    }
}

// 새로고침/직접 진입 시 해시로 뷰 복원
export function syncViewFromHash() {
    const viewId = location.hash.slice(1);
    if (viewId) applyView(viewId);
}

window.addEventListener('hashchange', () => {
    applyView(location.hash.slice(1));
});

// 모달 제어 공통 — 포커스 관리(열기 시 첫 입력요소, 닫기 시 원래 위치 복원) + Esc 닫기
let _lastFocusedElement = null;

const _FOCUSABLE = 'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

function _ensureFocusTrap(overlay) {
    if (overlay._trapHandler) return;
    overlay._trapHandler = (e) => {
        if (e.key !== 'Tab') return;
        const list = overlay.querySelectorAll(_FOCUSABLE);
        if (!list.length) return;
        const first = list[0];
        const last = list[list.length - 1];
        if (e.shiftKey && document.activeElement === first) {
            e.preventDefault();
            last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
            e.preventDefault();
            first.focus();
        }
    };
    overlay.addEventListener('keydown', overlay._trapHandler);
}

export function openModal(id) {
    const overlay = document.getElementById(id);
    if (!overlay) return;
    _lastFocusedElement = document.activeElement;
    overlay.classList.add('active');
    _ensureFocusTrap(overlay);
    const firstField = overlay.querySelector(_FOCUSABLE);
    if (firstField) firstField.focus();
}

export function closeModal(id) {
    const overlay = document.getElementById(id);
    if (!overlay) return;
    overlay.classList.remove('active');
    if (_lastFocusedElement && document.contains(_lastFocusedElement)) {
        _lastFocusedElement.focus();
    }
    _lastFocusedElement = null;
}

document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const openOverlay = document.querySelector('.modal-overlay.active');
    if (openOverlay) closeModal(openOverlay.id);
});
