// Follow the system theme until the user chooses a preference.
const theme = document.querySelector('[data-theme-select]');
if (theme) {
    try {
        const saved = localStorage.getItem('agent-worker-theme');
        if (['system', 'light', 'dark'].includes(saved)) theme.value = saved;
    } catch (error) {
        // Storage may be disabled by the browser.
    }
    function applyTheme() {
        document.documentElement.dataset.theme = theme.value;
    }
    applyTheme();
    theme.closest('label').hidden = false;
    theme.addEventListener('change', () => {
        applyTheme();
        try {
            localStorage.setItem('agent-worker-theme', theme.value);
        } catch (error) {
            // The preference still applies to this page.
        }
    });
}

function localizeResetTimes(region) {
    region.querySelectorAll('time[data-local-time]').forEach(time => {
        time.textContent = new Date(time.dateTime).toLocaleString(undefined, {
            year: 'numeric', month: 'short', day: 'numeric',
            hour: 'numeric', minute: '2-digit', second: '2-digit', timeZoneName: 'short',
        });
    });
}

// Each page subscribes to small invalidations and reads current state over HTTP.
const connection = document.querySelector('[data-connection]');
const actionError = document.querySelector('[data-action-error]');
let csrf = null;
let epoch = 0;
let socket;
let reconnectTimer;
let stopped = false;
let attempts = 0;
let latestHeartbeat = 0;

function connectionStatus(state, label) {
    connection.dataset.state = state;
    connection.firstChild.textContent = `${label} · `;
}

function updateTokens() {
    if (csrf !== null) {
        document.querySelectorAll('input[name="token"]').forEach(input => {
            input.value = csrf;
            input.defaultValue = csrf;
        });
    }
}

async function refreshSession(generation = epoch) {
    const response = await fetch('/api/v1/session');
    if (!response.ok) throw new Error('Management session is unavailable');
    const session = await response.json();
    if (generation === epoch) {
        csrf = session.csrf;
        updateTokens();
    }
}

// One in-flight request per component. Changes during a request cause another
// read, so a delayed response cannot overwrite a more recent response.
class Refresh {
    constructor(read) {
        this.read = read;
        this.pending = false;
        this.busy = false;
    }

    async request() {
        this.pending = true;
        if (this.busy) return;
        this.busy = true;
        try {
            while (this.pending && !stopped) {
                this.pending = false;
                await this.read(epoch);
            }
        } catch (error) {
            if (!stopped) socket?.close();
            if (!stopped) connectionStatus('disconnected', 'Update failed; information may be outdated');
        } finally {
            this.busy = false;
        }
    }
}

function formValues(form) {
    return JSON.stringify([...new FormData(form)].filter(([name]) => name !== 'token'));
}

let settingsBaseline = document.querySelector('[data-settings] form');
settingsBaseline = settingsBaseline ? formValues(settingsBaseline) : null;
const stale = document.querySelector('[data-settings-stale]');
let discardSettings = null;

function showHeartbeat() {
    document.querySelectorAll('[data-reconciliation-started]').forEach(elapsed => {
        if (!elapsed.dataset.reconciliationStarted) return;
        const seconds = Math.max(0, Math.floor(Date.now() / 1000 - Number(elapsed.dataset.reconciliationStarted)));
        elapsed.textContent = `${seconds} seconds`;
    });
    const heartbeat = document.querySelector('[data-heartbeat]');
    if (heartbeat && latestHeartbeat > Number(heartbeat.dataset.heartbeat)) {
        heartbeat.dataset.heartbeat = latestHeartbeat;
        heartbeat.textContent = new Date(latestHeartbeat * 1000).toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
    }
}

// Column filters are local to the browser and survive live inventory updates.
function filterRepositories(table) {
    const filters = [...table.querySelectorAll('[data-repository-filter]')]
        .map(input => [input.name.slice('filter-'.length), input.value.trim().toLowerCase()]);
    let matches = 0;
    table.querySelectorAll('[data-repository-row]').forEach(row => {
        const details = row.nextElementSibling;
        row.hidden = !filters.every(([column, filter]) => {
            const selector = `[data-column="${column}"]`;
            const cell = row.querySelector(selector) || details.querySelector(selector);
            const value = cell.dataset.filterValue ?? cell.textContent;
            return value.toLowerCase().includes(filter);
        });
        const expand = row.querySelector('[data-repository-expand]');
        details.hidden = row.hidden || expand.getAttribute('aria-expanded') !== 'true';
        if (!row.hidden) matches++;
    });
    table.querySelector('[data-repository-empty]').hidden = matches > 0;
}

const pendingRepositoryActions = new Set();

function prepareRepositoryTable(region, previous = null) {
    const table = region.querySelector('[data-repository-table]');
    if (!table) return;
    table.querySelector('[data-repository-filters]').hidden = false;
    table.querySelector('[data-repository-extra-filters]').hidden = false;
    const expanded = new Set([...(previous?.querySelectorAll('[data-repository-expand][aria-expanded="true"]') || [])]
        .map(button => button.dataset.repositoryExpand));
    table.querySelectorAll('[data-repository-expand]').forEach(button => {
        button.hidden = false;
        button.setAttribute('aria-expanded', String(expanded.has(button.dataset.repositoryExpand)));
    });
    const previousFilters = previous?.querySelectorAll('[data-repository-filter]');
    table.querySelectorAll('[data-repository-filter]').forEach((input, index) => {
        if (previousFilters?.[index]) input.value = previousFilters[index].value;
    });
    table.querySelectorAll('[data-repository-toggle]').forEach(checkbox => {
        checkbox.hidden = false;
        if (!checkbox.disabled && pendingRepositoryActions.has(checkbox.form.getAttribute('action'))) {
            checkbox.disabled = true;
            checkbox.dataset.pending = 'true';
        }
    });
    table.querySelectorAll('[data-repository-reconcile]').forEach(button => {
        if (pendingRepositoryActions.has(button.form.getAttribute('action'))) button.disabled = true;
    });
    filterRepositories(table);
}

prepareRepositoryTable(document);
if (document.querySelector('[data-reconciliation-started], [data-repository-table]')) {
    setInterval(showHeartbeat, 1000);
}
document.addEventListener('click', event => {
    const button = event.target.closest('[data-repository-expand]');
    if (!button) return;
    button.setAttribute('aria-expanded', String(button.getAttribute('aria-expanded') !== 'true'));
    filterRepositories(button.closest('[data-repository-table]'));
});
document.addEventListener('input', event => {
    if (event.target.matches('[data-repository-filter]')) {
        filterRepositories(event.target.closest('[data-repository-table]'));
    }
});
document.addEventListener('change', event => {
    const checkbox = event.target;
    if (!checkbox.matches('[data-repository-toggle]')) return;
    checkbox.form.elements.enabled.value = String(
        checkbox.checked === (checkbox.dataset.enabledWhenChecked === 'true')
    );
    checkbox.form.requestSubmit();
});

function replaceRegion(current, next) {
    prepareRepositoryTable(next, current);
    // Keep details open and restore table scrolling and keyboard focus.
    const active = document.activeElement;
    const focusable = 'a, button, input, select, summary, [tabindex]';
    let focusTarget = null;
    if (current.contains(active)) {
        const peers = [...current.querySelectorAll(focusable)];
        const replacements = [...next.querySelectorAll(focusable)];
        const formAction = active.closest('form')?.getAttribute('action');
        const href = active.getAttribute('href');
        const repositoryKey = active.dataset.repositoryExpand;
        const reconciliationLogKey = active.dataset.reconciliationLog;
        focusTarget = replacements.find(node => node.tagName === active.tagName &&
            (repositoryKey ? node.dataset.repositoryExpand === repositoryKey : reconciliationLogKey ? node.dataset.reconciliationLog === reconciliationLogKey : active.name ? node.name === active.name : href ? node.getAttribute('href') === href :
                formAction && node.closest('form')?.getAttribute('action') === formAction));
        focusTarget ||= replacements[peers.indexOf(active)];
    }
    current.querySelectorAll('details').forEach((detail, index) => {
        const replacement = next.querySelectorAll('details')[index];
        if (replacement) replacement.open = detail.open;
    });
    const scrolls = [...current.querySelectorAll('.table-wrap')].map(node => [node.scrollLeft, node.scrollTop]);
    if (current.outerHTML === next.outerHTML) return;
    const reconciliationScrolls = new Map([...current.querySelectorAll('[data-reconciliation-log]')].map(log => [
        log.dataset.reconciliationLog,
        {top: log.scrollTop, following: log.scrollHeight - log.clientHeight - log.scrollTop <= 8},
    ]));
    const [x, y] = [window.scrollX, window.scrollY];
    current.replaceWith(next);
    next.querySelectorAll('[data-reconciliation-log]').forEach(log => {
        const previous = reconciliationScrolls.get(log.dataset.reconciliationLog);
        log.scrollTop = !previous || previous.following ? log.scrollHeight : previous.top;
    });
    next.querySelectorAll('.table-wrap').forEach((node, index) => {
        if (scrolls[index]) [node.scrollLeft, node.scrollTop] = scrolls[index];
    });
    focusTarget?.focus({preventScroll: true});
    if (focusTarget instanceof HTMLInputElement && active instanceof HTMLInputElement && active.selectionStart !== null) {
        focusTarget.setSelectionRange(active.selectionStart, active.selectionEnd);
    }
    window.scrollTo(x, y);
    updateTokens();
    showHeartbeat();
}

const regions = [...document.querySelectorAll('[data-live]')].map(region => {
    const name = region.dataset.live;
    const dashboardQuery = region.hasAttribute('data-dashboard-query');
    const selector = `[data-live="${name}"]`;
    const refresh = new Refresh(async (generation) => {
        const response = await fetch(location.pathname + location.search, {
            headers: {'X-Live-Fragment': name},
        });
        if (!response.ok) throw new Error('Page update failed');
        const html = await response.text();
        if (stopped || (generation !== epoch && !dashboardQuery)) return;
        const next = new DOMParser().parseFromString(html, 'text/html').querySelector(selector);
        const current = document.querySelector(selector);
        if (!next || !current) throw new Error('Page fragment missing');
        if (current.hasAttribute('data-settings')) {
            const desired = formValues(next.querySelector('form'));
            const values = formValues(current.querySelector('form'));
            const editing = values !== settingsBaseline;
            if (editing && discardSettings !== values) {
                discardSettings = null;
                stale.hidden = desired === settingsBaseline;
                return;
            }
            discardSettings = null;
            stale.hidden = true;
            settingsBaseline = desired;
        }
        localizeResetTimes(next);
        replaceRegion(current, next);
        if (name === 'software-update') {
            const selection = document.querySelector('[data-software-selection]');
            if (selection) {
                selection.hidden = next.dataset.installAvailable !== 'true';
                if (selection.hidden && selection.querySelector('[name="confirmed"]')) {
                    selection.querySelector('[name="confirmed"]').checked = false;
                }
            }
        }
    });
    return {name, topics: region.dataset.topics.split(' '), refresh, dashboardQuery};
});

stale?.querySelector('[data-load-settings]').addEventListener('click', () => {
    discardSettings = formValues(document.querySelector('[data-settings] form'));
    regions.find(region => region.name === 'settings-desired').refresh.request();
});

const log = document.querySelector('[data-log-job]');
const followButton = document.querySelector('[data-log-follow]');
const maxLogChars = 262144;
let cursor = '';
let logInitialized = false;
let placeholder = true;
let following = true;

function jumpToLatest() {
    log.scrollTop = log.scrollHeight;
    following = true;
}

if (log) {
    followButton.hidden = false;
    followButton.addEventListener('click', jumpToLatest);
    log.addEventListener('scroll', () => {
        following = log.scrollHeight - log.scrollTop - log.clientHeight <= 8;
    });
    jumpToLatest();
}

const logRefresh = new Refresh(async (generation) => {
    if (!log) return;
    let more;
    do {
        const response = await fetch(`/api/v1/jobs/${log.dataset.logJob}/logs/stream?cursor=${encodeURIComponent(cursor)}`);
        if (!response.ok) throw new Error('Log update failed');
        const data = await response.json();
        if (generation !== epoch) return;
        const follow = following;
        if (data.reset || !logInitialized) {
            log.textContent = '';
            logInitialized = true;
            placeholder = true;
        }
        const existing = placeholder ? '' : log.textContent;
        const incoming = data.log.slice(-maxLogChars);
        const trim = Math.max(0, existing.length + incoming.length - maxLogChars);
        if (trim) {
            const previousHeight = log.scrollHeight;
            const previousTop = log.scrollTop;
            log.textContent = existing.slice(trim);
            log.scrollTop = Math.max(0, previousTop - (previousHeight - log.scrollHeight));
        } else if (!existing) {
            log.textContent = '';
        }
        log.append(document.createTextNode(incoming));
        // Keep a single text node so frequent small writes cannot grow the DOM.
        log.normalize();
        placeholder = !log.textContent;
        if (placeholder) log.textContent = 'No output captured yet.';
        if (follow) jumpToLatest();
        cursor = data.cursor;
        more = data.more;
    } while (more && !stopped);
});

function refreshTopics(types, event = {}) {
    const jobId = log ? Number(log.dataset.logJob) : null;
    const jobChanged = types.includes('jobs.changed') &&
        (!event.job_ids || event.job_ids.includes(jobId));
    for (const region of regions) {
        const interested = region.topics.some(topic => types.includes(topic) &&
            (topic !== 'jobs.changed' || !jobId || jobChanged ||
                (region.name === 'job-state' && document.querySelector('[data-job-state]')?.dataset.jobState === 'failed')));
        if (types.includes('sync') || interested) region.refresh.request();
    }
    if (log && (types.includes('sync') || jobChanged ||
        (types.includes('job.log.changed') && (!event.log_job_ids || event.log_job_ids.includes(jobId))))) {
        logRefresh.request();
    }
}

function scheduleReconnect() {
    if (stopped) return;
    epoch++;
    connectionStatus('disconnected', 'Disconnected; information may be outdated');
    const delay = Math.min(30000, 500 * 2 ** Math.min(attempts++, 6));
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(connect, delay * (0.5 + Math.random() * 0.5));
}

async function connect() {
    if (stopped) return;
    connectionStatus(attempts ? 'reconnecting' : 'connecting', attempts ? 'Reconnecting; information may be outdated' : 'Connecting');
    const generation = ++epoch;
    try {
        // Basic authentication is cached by URL prefix in browsers. A direct
        // visit to /jobs/42 may not yet authenticate the /api/v1/ prefix.
        await refreshSession(generation);
    } catch (error) {
        if (generation === epoch) scheduleReconnect();
        return;
    }
    if (stopped || generation !== epoch) return;
    const url = new URL('/api/v1/ws', location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const current = new WebSocket(url);
    socket = current;
    current.addEventListener('message', async event => {
        if (socket !== current) return;
        const data = JSON.parse(event.data);
        if (data.types.includes('sync')) {
            try {
                // The service could have restarted between the HTTP request
                // and the handshake. Refresh CSRF from the connected instance.
                await refreshSession(generation);
                if (generation !== epoch || current.readyState !== WebSocket.OPEN) return;
                attempts = 0;
                connectionStatus('connected', 'Connected');
                refreshTopics(['sync']);
            } catch (error) {
                current.close();
            }
            return;
        }
        if (data.types.includes('heartbeat.changed') && data.heartbeat) {
            latestHeartbeat = Math.max(latestHeartbeat, data.heartbeat);
            showHeartbeat();
        }
        refreshTopics(data.types, data);
    });
    current.addEventListener('close', () => {
        if (socket === current) scheduleReconnect();
    });
    current.addEventListener('error', () => current.close());
}

// Keep ordinary forms usable without JavaScript. With a live connection,
// submit through the same HTTP handlers and let invalidations refresh the UI.
document.addEventListener('submit', async event => {
    const form = event.target;
    const repositoryToggle = form.querySelector('[data-repository-toggle]');
    const reconcileButton = form.querySelector('[data-repository-reconcile]');
    const repositoryControl = repositoryToggle || reconcileButton;
    if (form.method !== 'post' || (!repositoryToggle && socket?.readyState !== WebSocket.OPEN)) return;
    event.preventDefault();
    const action = form.getAttribute('action');
    if (form.dataset.submitting || pendingRepositoryActions.has(action)) return;
    form.dataset.submitting = 'true';
    if (repositoryControl) {
        pendingRepositoryActions.add(action);
        repositoryControl.disabled = true;
        repositoryControl.dataset.pending = 'true';
    }
    const values = formValues(form);
    const send = () => fetch(form.action, {method: 'POST', body: new FormData(form), headers: {'X-Live-Action': '1'}});
    try {
        actionError.hidden = true;
        let response = await send();
        if (response.status === 403) {
            await refreshSession();
            // A stale CSRF token is possible when a request crosses a restart.
            if (form.elements.token) form.elements.token.value = csrf;
            response = await send();
        }
        if (!response.ok) {
            const data = await response.json();
            throw new Error(data.detail || 'Action failed');
        }
        if (form.isConnected && formValues(form) === values) {
            if (form.closest('[data-settings]')) settingsBaseline = values;
            if (form.elements.repository) form.elements.repository.value = '';
        }
        const path = new URL(form.action).pathname;
        if (path.includes('/software/') && form.elements.confirmed) form.elements.confirmed.checked = false;
        const topics = path.includes('/software/') ? ['software.changed'] :
            (path.includes('/settings') || path.includes('/invitation') || path.includes('/trusted-inviter')) ? ['configuration.changed'] :
            path.includes('/retry/') ? ['jobs.changed'] :
            path.includes('/repository') || path.includes('/monitoring') || path.includes('/remove/') ? ['repositories.changed'] : ['worker.changed'];
        if (!repositoryControl) refreshTopics(topics);
    } catch (error) {
        if (repositoryToggle) repositoryToggle.checked = repositoryToggle.defaultChecked;
        actionError.textContent = error.message;
        actionError.hidden = false;
    } finally {
        delete form.dataset.submitting;
        if (repositoryControl) {
            pendingRepositoryActions.delete(action);
            document.querySelectorAll('[data-repository-toggle][data-pending]').forEach(checkbox => {
                if (checkbox.form.getAttribute('action') === action) {
                    checkbox.disabled = false;
                    delete checkbox.dataset.pending;
                }
            });
            regions.find(region => region.name === 'repository-table')?.refresh.request();
        }
    }
});

window.addEventListener('pagehide', () => {
    stopped = true;
    epoch++;
    clearTimeout(reconnectTimer);
    socket?.close();
});
window.addEventListener('pageshow', event => {
    if (event.persisted) {
        stopped = false;
        connect();
    }
});
if ('WebSocket' in window) connect();

// Account queries are independent of job activity and should not delay the dashboard.
const dashboardQueries = regions.filter(region => region.dashboardQuery);
dashboardQueries.forEach(region => region.refresh.request());
const usageRegion = dashboardQueries.find(region => region.name === 'codex-usage');
if (usageRegion) {
    setInterval(() => {
        if (!stopped) usageRegion.refresh.request();
    }, 60000);
}
