/**
 * Ghost Panel - Main JavaScript
 * توابع اصلی جاوااسکریپت
 */

// ========== API Helper Functions ==========

const API_BASE = '';

// Auth is carried by the HttpOnly `access_token` cookie set by the server
// on login. No token is ever stored in localStorage, and no Authorization
// header is sent: every request uses `credentials: 'include'` so the
// browser attaches the cookie.

async function apiRequest(method, endpoint, data = null) {
    const options = {
        method,
        credentials: 'include',
        headers: {
            'Content-Type': 'application/json'
        }
    };

    if (data) {
        options.body = JSON.stringify(data);
    }

    const response = await fetch(`${API_BASE}${endpoint}`, options);

    if (response.status === 401) {
        window.location.href = '/login';
        throw new Error('Unauthorized');
    }

    const result = await response.json();

    if (!response.ok) {
        throw new Error(result.detail || 'خطا در درخواست');
    }

    return result;
}

async function apiGet(endpoint) {
    return apiRequest('GET', endpoint);
}

async function apiPost(endpoint, data = {}) {
    return apiRequest('POST', endpoint, data);
}

async function apiPut(endpoint, data) {
    return apiRequest('PUT', endpoint, data);
}

async function apiDelete(endpoint, body = null) {
    return apiRequest('DELETE', endpoint, body);
}

// ========== Authentication ==========

function checkAuth() {
    // Verify the session with the server instead of checking for a token
    // in localStorage (there is none anymore). The check is async, so this
    // returns true optimistically and redirects to /login if the session
    // turns out to be invalid.
    fetch('/api/auth/me', { credentials: 'include' }).then(response => {
        if (!response.ok) {
            window.location.href = '/login';
        }
    }).catch(() => {
        window.location.href = '/login';
    });
    return true;
}

async function logout() {
    // Clear the HttpOnly cookie server-side, then redirect.
    try {
        await fetch('/api/auth/logout', {method: 'POST', credentials: 'same-origin'});
    } catch (e) {
        // Best-effort: fall through to the local clear + redirect.
    }
    document.cookie = 'access_token=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/;';
    window.location.href = '/login';
}

// ========== UI Functions ==========

// Escape HTML special chars so backend/user messages are rendered as text,
// never as markup. Exposed globally for other templates/scripts.
function escapeHtml(value) {
    return String(value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}
window.escapeHtml = escapeHtml;

// Allow only a hex color (e.g. #6366f1) in a style attribute; anything else
// falls back. Shared by users.html, groups.html and rules.html, which used
// to carry identical copies of this function.
function safeHexColor(color) {
    return /^#[0-9a-fA-F]{3,8}$/.test(color || '') ? color : '#6366f1';
}

// Pagination shared by users.html and logs.html, which used to carry
// identical copies. Renders the same buttons as before (prev/next, window
// of +/-2 pages around the current page, ellipsis); page buttons carry a
// data-page attribute and clicks are delegated to `onPage` instead of an
// inline onclick="goToPage(N)" handler.
function renderPagination(containerId, data, currentPage, onPage) {
    const container = document.getElementById(containerId);
    if (!container) return;
    if (data.pages <= 1) {
        container.innerHTML = '';
        container.onclick = null;
        return;
    }

    let html = '';

    if (currentPage > 1) {
        html += `<button class="page-btn" data-page="${currentPage - 1}">قبلی</button>`;
    }

    for (let i = 1; i <= data.pages; i++) {
        if (i === 1 || i === data.pages || (i >= currentPage - 2 && i <= currentPage + 2)) {
            html += `<button class="page-btn ${i === currentPage ? 'active' : ''}" data-page="${i}">${i}</button>`;
        } else if (i === currentPage - 3 || i === currentPage + 3) {
            html += '<span class="page-ellipsis">...</span>';
        }
    }

    if (currentPage < data.pages) {
        html += `<button class="page-btn" data-page="${currentPage + 1}">بعدی</button>`;
    }

    container.innerHTML = html;
    container.onclick = (event) => {
        const btn = event.target.closest('[data-page]');
        if (!btn) return;
        onPage(Number(btn.dataset.page));
    };
}

// Toast notifications
function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    if (!container) return;

    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    toast.innerHTML = `
        <span class="toast-message">${escapeHtml(message)}</span>
        <button class="toast-close" onclick="this.parentElement.remove()">×</button>
    `;

    container.appendChild(toast);

    // Auto remove after 4 seconds
    setTimeout(() => {
        toast.classList.add('fade-out');
        setTimeout(() => toast.remove(), 300);
    }, 4000);
}

// Sidebar toggle — on mobile the sidebar slides in as an overlay
// (class .active + #sidebar-overlay); on desktop it collapses.
// Desktop/mobile states are mutually exclusive: entering one mode clears
// the other's classes, so a stuck .collapsed can never shrink the
// mobile sidebar into a sliver (and vice versa).
function toggleSidebar() {
    const sidebar = document.querySelector('.sidebar');
    const overlay = document.getElementById('sidebar-overlay');
    const main = document.querySelector('.main-content');
    if (window.innerWidth <= 768) {
        sidebar.classList.remove('collapsed');
        if (main) main.classList.remove('expanded');
        sidebar.classList.toggle('active');
        if (overlay) overlay.classList.toggle('visible');
    } else {
        sidebar.classList.remove('active');
        if (overlay) overlay.classList.remove('visible');
        sidebar.classList.toggle('collapsed');
        if (main) main.classList.toggle('expanded');
    }
}

// Theme toggle
function toggleTheme() {
    const currentTheme = document.documentElement.getAttribute('data-theme') || 'dark';
    const newTheme = currentTheme === 'dark' ? 'light' : 'dark';
    applyTheme(newTheme);
    localStorage.setItem('theme', newTheme);
}

function applyTheme(theme) {
    if (theme === 'auto') {
        const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
        theme = prefersDark ? 'dark' : 'light';
    }
    document.documentElement.setAttribute('data-theme', theme);
}

// ========== Formatting Functions ==========

function formatBytes(bytes) {
    if (bytes === 0) return '0 B';
    if (bytes < 0) return '∞';

    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));

    return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}

function parseServerDate(dateStr) {
    if (!dateStr) return null;
    // Assuming backend returns UTC datetimes without timezone offset
    if (!dateStr.endsWith('Z') && !dateStr.includes('+') && dateStr.includes('T')) {
        dateStr += 'Z';
    }
    return new Date(dateStr);
}

function formatDate(dateStr) {
    if (!dateStr) return '-';
    const date = parseServerDate(dateStr);
    return date.toLocaleDateString('fa-IR');
}

function formatTime(dateStr) {
    if (!dateStr) return '-';
    const date = parseServerDate(dateStr);
    return date.toLocaleTimeString('fa-IR', { hour: '2-digit', minute: '2-digit' });
}

// ========== Server Status ==========

// Server status (sidebar): neutral "در حال بررسی..." until the first
// successful fetch — never "متوقف" for a load that has not happened
// yet. A failed fetch retries once after 3 s; only a fetch that
// actually returns online:false shows "متوقف". A later failure keeps
// the last-known state.
let serverStatusLoaded = false;
let serverStatusRetryTimer = null;

async function updateServerStatus() {
    try {
        const status = await apiGet('/api/dashboard/server-status');
        serverStatusLoaded = true;
        const container = document.getElementById('server-status');

        if (container) {
            container.className = `server-status ${status.online ? 'online' : 'offline'}`;
            container.innerHTML = `
                <span class="status-dot ${status.online ? 'pulse' : ''}"></span>
                <span class="status-text">${status.online ? 'در حال اجرا' : 'متوقف'}</span>
            `;
        }
    } catch (error) {
        console.error('Error updating server status:', error);
        if (!serverStatusLoaded && !serverStatusRetryTimer) {
            serverStatusRetryTimer = setTimeout(() => {
                serverStatusRetryTimer = null;
                updateServerStatus();
            }, 3000);
        }
    }
}

// ========== Initialization ==========

document.addEventListener('DOMContentLoaded', () => {
    // Apply saved theme
    const savedTheme = localStorage.getItem('theme') || 'dark';
    applyTheme(savedTheme);

    // Update server status periodically (on pages with sidebar)
    if (document.getElementById('server-status')) {
        updateServerStatus();
        setInterval(updateServerStatus, 30000);
    }

    // Close the mobile sidebar after navigating to a page
    document.querySelectorAll('.nav-item').forEach(item => {
        item.addEventListener('click', () => {
            if (window.innerWidth <= 768) {
                document.querySelector('.sidebar').classList.remove('active');
                const overlay = document.getElementById('sidebar-overlay');
                if (overlay) overlay.classList.remove('visible');
            }
        });
    });

    // Close modal on escape
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            const modal = document.querySelector('.modal.active');
            if (modal) {
                modal.classList.remove('active');
            }
        }
    });
});
