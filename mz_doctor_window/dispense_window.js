/**
 * 发药窗口 - 手动选择患者发药（跨窗口共享池）
 */
function getApiConfig() {
    const host = window.location.hostname;
    const portMap = {
        'oa.nsyy.com.cn': 6080, '192.168.3.12': 6080,
        '192.168.124.9':  8081, '127.0.0.1': 8081, 'localhost': 8081,
    };
    let port = portMap[host] || (host.includes('192.168.124') ? 8081 : 8081);
    return {
        apiBase: `http://${host}:${port}/mz`,
        wsUrl:   `ws://${host}:${port}/mz`,
    };
}

const config = getApiConfig();
const API_BASE = config.apiBase;
const WS_URL   = config.wsUrl;

let currentWindowId = null;
let currentWindowInfo = null;
let currentCalls = [];
let isCalling = false;
let ws = null;
let refreshTimer = null;
let refreshDebounceTimer = null;

const REFRESH_INTERVAL = 15000;
const DEBOUNCE_DELAY = 1500;

document.addEventListener('DOMContentLoaded', () => {
    init();
    document.getElementById('switchWindowBtn').addEventListener('click', () => {
        const newId = parseInt(document.getElementById('windowSelect').value);
        if (newId && newId !== currentWindowId) switchWindow(newId);
    });
    document.getElementById('completeBtn').addEventListener('click', completeService);
    document.getElementById('skipBtn').addEventListener('click', skipCurrent);
    document.getElementById('recallBtn').addEventListener('click', recallCurrent);
    document.getElementById('refreshBtn').addEventListener('click', loadQueueData);

    document.querySelectorAll('.tab-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
            this.classList.add('active');
            const tab = this.dataset.tab;
            document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
            document.getElementById(tab + 'TabContent').classList.add('active');
        });
    });

    window.addEventListener('beforeunload', () => {
        if (refreshTimer) clearInterval(refreshTimer);
        if (ws) ws.close();
    });
});

async function init() {
    const allWindows = await fetchAllWindows();
    const pharmacyWindows = {};
    for (const [id, info] of Object.entries(allWindows || {})) {
        if (['medicine', 'pharmacy'].includes(info.window_type)) pharmacyWindows[id] = info;
    }
    if (Object.keys(pharmacyWindows).length === 0) {
        alert('未配置发药窗口，请在 hqs_windows 中创建 window_type="pharmacy" 的窗口');
        return;
    }
    let savedId = parseInt(localStorage.getItem('pharmacyWindowId'));
    if (!savedId || !pharmacyWindows[savedId]) {
        savedId = parseInt(Object.keys(pharmacyWindows)[0]);
    }
    renderWindowSelect(pharmacyWindows, savedId);
    await switchWindow(savedId);
    startAutoRefresh();
}

async function fetchAllWindows() {
    try {
        const resp = await fetch(`${API_BASE}/windows`);
        if (resp.ok) return await resp.json();
    } catch (e) { console.error(e); }
    return {};
}

function renderWindowSelect(windows, selectedId) {
    const select = document.getElementById('windowSelect');
    select.innerHTML = '';
    Object.entries(windows).forEach(([id, info]) => {
        const opt = document.createElement('option');
        opt.value = id;
        opt.textContent = info.window_name || `窗口${id}`;
        if (parseInt(id) === parseInt(selectedId)) opt.selected = true;
        select.appendChild(opt);
    });
}

async function switchWindow(windowId) {
    currentWindowId = windowId;
    localStorage.setItem('pharmacyWindowId', windowId);

    const allWindows = await fetchAllWindows();
    currentWindowInfo = allWindows[windowId] || null;
    document.getElementById('windowSelect').value = windowId;
    document.getElementById('windowName').textContent =
        currentWindowInfo?.window_name || `窗口${windowId}`;

    if (ws) { ws.close(); ws = null; }
    if (refreshTimer) { clearInterval(refreshTimer); refreshTimer = null; }
    currentCalls = [];
    updateCurrentCallDisplay([]);

    initWebSocket();
    await loadQueueData();
    startAutoRefresh();
}

async function loadQueueData() {
    try {
        const resp = await fetch(`${API_BASE}/api/pharmacy/dispense-queue?window_id=${currentWindowId}`);
        if (!resp.ok) return;
        const data = await resp.json();

        renderReadyList(data.ready || []);
        renderCompletedList(data.completed || []);
        renderSkippedList(data.skipped || []);

        currentCalls = data.calling || [];
        updateCurrentCallDisplay(currentCalls);
    } catch (e) {
        console.error('加载发药队列失败:', e);
    }
}

function renderReadyList(items) {
    const container = document.getElementById('readyList');
    document.getElementById('readyCount').textContent = items.length;
    if (items.length === 0) {
        container.innerHTML = '<div class="empty-state"><span>暂无待发药患者</span></div>';
        return;
    }
    const fragment = document.createDocumentFragment();
    items.forEach(item => {
        const div = document.createElement('div');
        div.className = 'history-item';
        div.style.background = '#F0FDF4';
        const busy = currentCalls.length > 0;
        div.innerHTML = `
            <div class="history-info">
                <span class="history-number">${item.queue_number}</span>
                <span class="history-name">${item.patient_name || '患者'}</span>
                <span class="history-biz">${item.business_name || '门诊取药'}</span>
                <span class="history-status" style="background:#D1FAE5;color:#10B981;">药已配好</span>
                ${item.consis_status == 1 ? '<span style="background:#EFF6FF;color:#3B82F6;font-size:12px;padding:2px 6px;border-radius:4px;margin-left:8px;">已推摆药机</span>' : ''}
                <span class="history-time">配药：${item.medication_time || '--'}</span>
            </div>
            <button class="btn btn-primary" ${busy ? 'disabled' : ''}
                    style="padding:6px 16px;font-size:.9rem;"
                    data-q="${item.queue_number}"
                    data-n="${(item.patient_name || '').replace(/"/g, '&quot;')}">呼叫</button>
        `;
        if (!busy) {
            div.querySelector('button').addEventListener('click', (e) => {
                callPatient(e.target.dataset.q, e.target.dataset.n);
            });
        }
        fragment.appendChild(div);
    });
    container.innerHTML = '';
    container.appendChild(fragment);
}

function renderCompletedList(items) {
    const container = document.getElementById('completedList');
    document.getElementById('completedCount').textContent = items.length;
    if (items.length === 0) {
        container.innerHTML = '<div class="empty-state"><span>今日暂无已发药记录</span></div>';
        return;
    }
    container.innerHTML = items.map(item => `
        <div class="history-item">
            <div class="history-info">
                <span class="history-number">${item.queue_number}</span>
                <span class="history-name">${item.patient_name || '患者'}</span>
                <span class="history-status status-completed">已发药</span>
            </div>
            <span class="history-time">${item.complete_time || ''}</span>
        </div>
    `).join('');
}

function renderSkippedList(items) {
    const container = document.getElementById('skippedList');
    document.getElementById('skippedCount').textContent = items.length;
    if (items.length === 0) {
        container.innerHTML = '<div class="empty-state"><span>今日无过号</span></div>';
        return;
    }
    const fragment = document.createDocumentFragment();
    items.forEach(item => {
        const div = document.createElement('div');
        div.className = 'history-item';
        div.innerHTML = `
            <div class="history-info">
                <span class="history-number">${item.queue_number}</span>
                <span class="history-name">${item.patient_name || '患者'}</span>
                <span class="history-status status-skipped">已过号</span>
                <span class="history-time">${item.skip_time || ''}</span>
            </div>
            <button class="btn btn-reactivate"
                data-p="${item.patient_id}"
                data-q="${item.queue_number}">重新激活</button>
        `;
        div.querySelector('button').addEventListener('click', (e) => {
            wakeUp(e.target.dataset.p, e.target.dataset.q);
        });
        fragment.appendChild(div);
    });
    container.innerHTML = '';
    container.appendChild(fragment);
}

function updateCurrentCallDisplay(calls) {
    const numberEl = document.getElementById('callNumber');
    const nameEl = document.getElementById('patientName');
    if (!calls || calls.length === 0) {
        numberEl.textContent = '---';
        nameEl.textContent = '从下方列表选择患者呼叫';
        return;
    }
    numberEl.textContent = calls.map(c => c.queue_number).join('、');
    nameEl.textContent   = calls.map(c => c.patient_name || '患者').join('、');
}

async function callPatient(queueNumber, patientName) {
    if (currentCalls.length > 0) { showToast('请先完成或跳过当前患者'); return; }
    if (isCalling) return;
    isCalling = true;
    try {
        const resp = await fetch(`${API_BASE}/api/pharmacy/dispense-call`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                window_id: currentWindowId,
                queue_number: queueNumber,
                patient_name: patientName || '',
            }),
        });
        const result = await resp.json();
        if (result.success) {
            currentCalls = [result.queue];
            updateCurrentCallDisplay(currentCalls);
            playVoice(queueNumber, patientName);
            animateCall();
            scheduleRefresh();
        } else {
            showToast(result.message || '呼叫失败');
            scheduleRefresh();
        }
    } catch (e) { showToast('网络错误'); }
    finally { isCalling = false; }
}

async function completeService() {
    if (currentCalls.length === 0) { showToast('没有正在服务的患者'); return; }
    if (isCalling) return;
    isCalling = true;
    const target = currentCalls[0];
    try {
        const resp = await fetch(`${API_BASE}/api/pharmacy/dispense-complete`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                queue_number: target.queue_number,
                window_id: currentWindowId,
                status: 2,
            }),
        });
        const result = await resp.json();
        if (result.success) {
            currentCalls = currentCalls.filter(c => c.queue_number !== target.queue_number);
            updateCurrentCallDisplay(currentCalls);
            scheduleRefresh();
        } else { showToast('完成失败'); }
    } catch (e) { showToast('网络错误'); }
    finally { isCalling = false; }
}

async function skipCurrent() {
    if (currentCalls.length === 0) { showToast('没有正在服务的患者'); return; }
    if (isCalling) return;
    isCalling = true;
    const target = currentCalls[0];
    try {
        const resp = await fetch(`${API_BASE}/api/pharmacy/dispense-skip`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ queue_number: target.queue_number, reason: '过号' }),
        });
        const result = await resp.json();
        if (result.success) {
            currentCalls = currentCalls.filter(c => c.queue_number !== target.queue_number);
            updateCurrentCallDisplay(currentCalls);
            scheduleRefresh();
        }
    } catch (e) { showToast('网络错误'); }
    finally { isCalling = false; }
}

async function wakeUp(patientId, queueNumber) {
    try {
        const resp = await fetch(`${API_BASE}/api/pharmacy/dispense-wakeup`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                patient_id: patientId,
                queue_number: queueNumber,
                business_type: 'medicine',
                window_id: currentWindowId,
            }),
        });
        const result = await resp.json();
        if (result.success) { showToast('重新激活成功'); scheduleRefresh(); }
        else { showToast(result.detail || '重新激活失败'); }
    } catch (e) { showToast('网络错误'); }
}

async function recallCurrent() {
    if (currentCalls.length === 0) { showToast('没有正在服务的患者'); return; }
    const names = currentCalls.map(c => c.patient_name || '').filter(Boolean).join('、');
    const numbers = currentCalls.map(c => c.queue_number).filter(Boolean).join('、');
    await playVoice(numbers, names);
    animateCall();
}

function animateCall() {
    const card = document.querySelector('.current-call-card');
    if (card) {
        card.classList.add('calling-animation');
        setTimeout(() => card.classList.remove('calling-animation'), 1500);
    }
}

async function playVoice(queueNumber, patientName) {
    try {
        await fetch(`${API_BASE}/api/tts_call`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                call_type: 'tts_call',
                business_type: 'medicine',
                business_id: '1',
                queue_number: queueNumber,
                patient_name: patientName || '',
                window_id: currentWindowId,
            }),
        });
    } catch (e) { console.warn('语音调用失败:', e); }
}

function initWebSocket() {
    if (!currentWindowId) return;
    ws = new WebSocket(`${WS_URL}/ws/window/${currentWindowId}`);
    ws.onopen = () => { console.log('发药窗口 WebSocket 已连接'); ws.send('get_status'); };
    ws.onmessage = (event) => {
        if (event.data === 'pong') return;
        try {
            const data = JSON.parse(event.data);
            if (data.type === 'pharmacy_update' ||
                data.type === 'dispense_call_success' ||
                data.type === 'dispense_complete_success') {
                if (data.type === 'pharmacy_update') scheduleRefresh();
            }
        } catch (e) { /* ignore */ }
    };
    ws.onerror = () => console.warn('WebSocket 连接错误');
    ws.onclose = () => setTimeout(() => initWebSocket(), 3000);
}

function scheduleRefresh() {
    if (refreshDebounceTimer) clearTimeout(refreshDebounceTimer);
    refreshDebounceTimer = setTimeout(loadQueueData, DEBOUNCE_DELAY);
}

function startAutoRefresh() {
    if (refreshTimer) clearInterval(refreshTimer);
    refreshTimer = setInterval(loadQueueData, REFRESH_INTERVAL);
}

function showToast(message) {
    const toast = document.createElement('div');
    toast.textContent = message;
    toast.style.cssText = `
        position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%);
        background: rgba(0,0,0,0.8); color: #fff; padding: 8px 16px;
        border-radius: 8px; z-index: 10000; font-size: 14px;`;
    document.body.appendChild(toast);
    setTimeout(() => toast.remove(), 2000);
}