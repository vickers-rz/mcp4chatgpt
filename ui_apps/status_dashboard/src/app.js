import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

const root = document.getElementById('app');

let snapshot = null;
let loading = false;
let lastError = null;
let actionMessage = null;
let cwdFilter = '';
let selectedTaskId = null;
let selectedJobId = null;
let hostCaps = {};

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'className') {
        node.className = String(value);
      } else if (key === 'style' && typeof value === 'object') {
        for (const [prop, propVal] of Object.entries(value)) {
          node.style.setProperty(prop, String(propVal));
        }
      } else if (key.startsWith('on') && typeof value === 'function') {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else {
        node.setAttribute(key, value === true ? '' : String(value));
      }
    }
  }
  for (const child of children) {
    if (child === undefined || child === null || child === false) continue;
    node.appendChild(
      child instanceof Node ? child : document.createTextNode(String(child)),
    );
  }
  return node;
}

function shortOid(value) {
  return typeof value === 'string' && value.length >= 7 ? value.slice(0, 7) : (value || '—');
}

function formatTime(iso) {
  if (!iso) return '—';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return String(iso);
  return parsed.toLocaleString();
}

function badgeToneForState(state) {
  const s = String(state || '').toLowerCase();
  if (['running', 'ok', 'connected', 'succeeded', 'validated', 'published', 'integrated', 'passed'].includes(s)) {
    return 'ok';
  }
  if (['deferred', 'pending', 'editing', 'starting', 'stale', 'stopped'].includes(s)) {
    return 'warn';
  }
  if (['degraded', 'failed', 'error', 'orphaned', 'cancelled', 'unknown'].includes(s)) {
    return 'bad';
  }
  return 'info';
}

function badge(label, tone) {
  return el('span', {className: `badge ${tone || 'info'}`}, label);
}

const VALIDATION_BADGES = {
  valid: {label: 'valid', tone: 'ok'},
  stale: {label: 'stale', tone: 'warn'},
  not_validated: {label: 'not validated', tone: 'warn'},
  failed: {label: 'failed', tone: 'bad'},
  inspect_error: {label: 'inspect error', tone: 'bad'},
  recorded: {label: 'recorded', tone: 'info'},
};

function validationStatus(task) {
  const key =
    task?.validation_status ||
    (task?.inspect_error
      ? 'inspect_error'
      : !task?.validation
        ? 'not_validated'
        : task.validation_current === false
          ? 'stale'
          : 'valid');
  return VALIDATION_BADGES[key] || {label: String(key), tone: 'info'};
}

function buildDiagnosticSummary(data) {
  if (!data) return 'No MCP4ChatGPT status snapshot loaded.';
  const downstreamIssues = (data.downstream || []).filter((d) => d.state === 'degraded' || d.state === 'failed');
  const staleTasks = (data.coding_tasks || []).filter((t) => ['stale', 'failed', 'inspect error'].includes(validationStatus(t).label));
  const badJobs = (data.jobs || []).filter((j) => j.orphaned || ['failed', 'unknown'].includes(String(j.state || '').toLowerCase()));
  return JSON.stringify({
    fetched_at: data.fetched_at,
    service: {
      name: data.service?.name,
      version: data.service?.version,
      instance: data.service?.server_instance_id,
      exposure: data.service?.tool_catalog?.exposure,
      capabilities: data.service?.tool_catalog?.capability_count,
    },
    caller: data.caller,
    chrome_extension: {connected: Boolean(data.chrome_extension?.connected)},
    degraded_downstream: downstreamIssues.map((d) => ({id: d.id, state: d.state, error: d.last_error})),
    attention_tasks: staleTasks.map((t) => ({task_id: t.task_id, state: t.state, validation: validationStatus(t).label})),
    attention_jobs: badJobs.map((j) => ({job_id: j.job_id, state: j.state, orphaned: Boolean(j.orphaned)})),
  }, null, 2);
}

function hasAttentionItems(data) {
  if (!data) return false;
  if ((data.downstream || []).some((d) => d.state === 'degraded' || d.state === 'failed')) return true;
  if ((data.coding_tasks || []).some((t) => ['stale', 'failed', 'inspect error'].includes(validationStatus(t).label))) return true;
  if ((data.jobs || []).some((j) => j.orphaned || ['failed', 'unknown'].includes(String(j.state || '').toLowerCase()))) return true;
  return false;
}

function renderResponsiveTable(captionId, captionText, columns, rows, onRowClick) {
  const labelStyle = {};
  columns.forEach((col, index) => {
    labelStyle[`--label-${index + 1}`] = JSON.stringify(col);
  });

  const thead = el(
    'thead',
    null,
    el('tr', null, ...columns.map((col) => el('th', {scope: 'col'}, col))),
  );
  const tbody = el(
    'tbody',
    null,
    ...rows.map((row) => {
      const attrs = onRowClick && row.key !== undefined
        ? {
            className: 'selectable',
            onClick: () => onRowClick(row.key),
          }
        : null;
      return el(
        'tr',
        attrs,
        ...row.cells.map((cell, idx) =>
          idx === 0
            ? el('th', {scope: 'row'}, cell)
            : el('td', null, cell),
        ),
      );
    }),
  );

  return el(
    'div',
    {
      className: 'table-wrapper',
      tabindex: '0',
      role: 'region',
      'aria-labelledby': captionId,
    },
    el(
      'table',
      {style: labelStyle},
      el('caption', {id: captionId}, captionText),
      thead,
      tbody,
    ),
  );
}

function applyTheme(ctx) {
  if (!ctx) return;
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.style.colorScheme = ctx.theme === 'dark' ? 'dark' : 'light';
  }
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
}

async function fetchDashboard(extraArgs) {
  if (!hostCaps?.serverTools) {
    lastError = 'Host does not expose serverTools for live refresh.';
    render();
    return;
  }
  loading = true;
  lastError = null;
  actionMessage = null;
  render();
  const args = {};
  const trimmedCwd = cwdFilter.trim();
  if (trimmedCwd) args.cwd = trimmedCwd;
  if (selectedJobId) args.job_id = selectedJobId;
  if (extraArgs && typeof extraArgs === 'object') {
    Object.assign(args, extraArgs);
  }
  try {
    const result = await app.callServerTool({
      name: 'status_dashboard',
      arguments: args,
    });
    if (result?.isError) {
      const text = (result.content || []).find((c) => c?.type === 'text')?.text || 'Tool returned an error.';
      throw new Error(text);
    }
    if (result?.structuredContent) {
      snapshot = result.structuredContent;
    } else {
      throw new Error('Dashboard response did not include structuredContent.');
    }
  } catch (err) {
    lastError = err instanceof Error ? err.message : String(err);
  } finally {
    loading = false;
    render();
  }
}

async function attachContext() {
  if (!hostCaps?.updateModelContext || !snapshot) return;
  try {
    await app.updateModelContext({
      content: [
        {
          type: 'text',
          text: buildDiagnosticSummary(snapshot),
          _meta: {
            'com.google.antigravity/ui': {
              label: 'MCP4ChatGPT Status',
              description: 'Current MCP4ChatGPT health, jobs, and coding tasks snapshot',
            },
          },
        },
      ],
    });
    actionMessage = 'Attached snapshot summary to your next prompt.';
  } catch (err) {
    lastError = `Failed to attach context: ${err instanceof Error ? err.message : String(err)}`;
  }
  render();
}

async function askDiagnose() {
  if (!hostCaps?.message || !snapshot) return;
  try {
    await app.sendMessage({
      role: 'user',
      content: [
        {
          type: 'text',
          text: `Please diagnose the issues shown in this read-only MCP4ChatGPT status snapshot:\n\n${buildDiagnosticSummary(snapshot)}`,
        },
      ],
    });
    actionMessage = 'Sent diagnostic request to conversation.';
  } catch (err) {
    lastError = `Failed to send message: ${err instanceof Error ? err.message : String(err)}`;
  }
  render();
}

function renderSummaryCards(data) {
  const svc = data.service || {};
  const cat = svc.tool_catalog || {};
  const ext = data.chrome_extension || {};
  const comp = svc.computer || {};
  return el(
    'div',
    {className: 'cards'},
    el(
      'div',
      {className: 'card'},
      el('div', {className: 'card-label'}, 'Core Service'),
      el('div', {className: 'card-value'}, `${svc.name || 'mcp4chatgpt'} v${svc.version || '?'}`),
      el('div', {className: 'card-sub'}, `Exposure: ${cat.exposure || '—'} · ${cat.capability_count ?? '—'} capabilities`),
      el('div', {className: 'card-sub'}, svc.personal_full_access ? 'Mode: personal full-access' : 'Mode: guarded'),
    ),
    el(
      'div',
      {className: 'card'},
      el('div', {className: 'card-label'}, 'Caller Access'),
      el('div', {className: 'card-value'}, data.caller?.profile || 'full'),
      el('div', {className: 'card-sub mono'}, data.caller?.principal || '—'),
    ),
    el(
      'div',
      {className: 'card'},
      el('div', {className: 'card-label'}, 'Chrome Extension'),
      el('div', {className: 'card-value'}, badge(ext.connected ? 'connected' : 'disconnected', ext.connected ? 'ok' : 'warn')),
      el('div', {className: 'card-sub'}, ext.version ? `v${ext.version} · uptime ${ext.uptime_sec ?? 0}s` : 'No active bridge session'),
    ),
    el(
      'div',
      {className: 'card'},
      el('div', {className: 'card-label'}, 'Computer Use'),
      el('div', {className: 'card-value'}, comp.mode || 'off'),
      el('div', {className: 'card-sub'}, `${comp.backend || 'native'} · ${comp.platform || '—'} · ${comp.allowed_apps_count ?? 0} rules`),
    ),
  );
}

function renderDownstreamSection(data) {
  const items = data.downstream || [];
  const header = el(
    'div',
    {className: 'section-header'},
    el('h2', null, 'Downstream MCP Integrations'),
    badge(`${items.length} configured`, 'info'),
  );
  if (!items.length) {
    return el('section', {className: 'section'}, header, el('div', {className: 'empty'}, 'No downstream MCP servers reported.'));
  }
  const rows = items.map((ds) => ({
    cells: [
      el('span', {className: 'mono'}, ds.id || ds.name || '—'),
      badge(ds.state || 'unknown', badgeToneForState(ds.state)),
      String(ds.tool_count ?? 0),
      ds.pid ? String(ds.pid) : '—',
      el('span', {className: 'mono'}, ds.last_error || ds.catalog_error || '—'),
    ],
  }));
  return el(
    'section',
    {className: 'section'},
    header,
    renderResponsiveTable(
      'downstream-table-caption',
      'Configured downstream MCP integrations',
      ['ID', 'State', 'Tools', 'PID', 'Error'],
      rows,
    ),
  );
}

function renderCodingTasksSection(data) {
  const tasks = data.coding_tasks || [];
  const header = el(
    'div',
    {className: 'section-header'},
    el('h2', null, 'Coding Tasks (Scoped)'),
    badge(`${tasks.length} visible`, 'info'),
  );
  const children = [header];
  if (data.errors?.coding_tasks) {
    children.push(el('div', {className: 'notice danger'}, `Coding tasks query error: ${data.errors.coding_tasks}`));
  }
  if (!tasks.length) {
    children.push(el('div', {className: 'empty'}, 'No coding tasks visible for this caller and workspace filter.'));
    return el('section', {className: 'section'}, ...children);
  }
  const rows = tasks.map((task) => {
    const val = validationStatus(task);
    const commits = `${shortOid(task.base_commit)} → ${shortOid(task.candidate_commit || task.published_commit)}`;
    const pubInt = task.integrated_source_commit
      ? `integrated ${shortOid(task.integrated_source_commit)}`
      : task.published_commit
        ? `published ${shortOid(task.published_commit)}`
        : 'unpublished';
    return {
      key: task.task_id,
      cells: [
        el('span', {className: 'mono'}, task.task_id || '—'),
        badge(task.state || 'unknown', badgeToneForState(task.state)),
        el('span', {className: 'mono'}, commits),
        badge(val.label, val.tone),
        el('span', {className: 'mono'}, pubInt),
      ],
    };
  });
  children.push(
    renderResponsiveTable(
      'coding-tasks-caption',
      'Principal-scoped coding tasks',
      ['Task ID', 'State', 'Commits', 'Validation', 'Publish / Integrate'],
      rows,
      (taskId) => {
        selectedTaskId = selectedTaskId === taskId ? null : taskId;
        render();
      },
    ),
  );
  const selected = tasks.find((t) => t.task_id === selectedTaskId);
  if (selected) {
    children.push(
      el(
        'div',
        {className: 'detail-panel'},
        el(
          'div',
          {className: 'section-header'},
          el('strong', null, `Task Detail: ${selected.task_id}`),
          el('button', {type: 'button', onClick: () => { selectedTaskId = null; render(); }}, 'Close'),
        ),
        el('div', {className: 'card-sub mono'}, `Repo: ${selected.source_repo || '—'}`),
        el('div', {className: 'card-sub mono'}, `Declared paths: ${(selected.declared_paths || []).join(', ') || '—'}`),
        el('pre', null, JSON.stringify({
          state: selected.state,
          base_commit: selected.base_commit,
          validation: selected.validation,
          published_commit: selected.published_commit,
          integrated_source_commit: selected.integrated_source_commit,
          inspect_error: selected.inspect_error,
        }, null, 2)),
      ),
    );
  }
  return el('section', {className: 'section'}, ...children);
}

function renderJobsSection(data) {
  const jobs = data.jobs || [];
  const header = el(
    'div',
    {className: 'section-header'},
    el('h2', null, 'Durable Local Jobs (Scoped)'),
    badge(`${jobs.length} visible`, 'info'),
  );
  const children = [header];
  if (data.errors?.jobs) {
    children.push(el('div', {className: 'notice danger'}, `Jobs query error: ${data.errors.jobs}`));
  }
  if (data.errors?.job_logs) {
    children.push(el('div', {className: 'notice danger'}, `Job logs error: ${data.errors.job_logs}`));
  }
  if (!jobs.length) {
    children.push(el('div', {className: 'empty'}, 'No durable local jobs visible for this caller.'));
    return el('section', {className: 'section'}, ...children);
  }
  const rows = jobs.map((job) => {
    const aliveLabel = job.orphaned ? 'orphaned' : (job.process_alive ? 'alive' : 'exited');
    const aliveTone = job.orphaned ? 'bad' : (job.process_alive ? 'ok' : 'info');
    const action = hostCaps?.serverTools
      ? el(
          'button',
          {
            type: 'button',
            onClick: () => {
              selectedJobId = job.job_id;
              fetchDashboard({job_id: job.job_id});
            },
          },
          'View Logs',
        )
      : '—';
    return {
      cells: [
        el('span', {className: 'mono'}, job.job_id || '—'),
        el('span', {className: 'mono'}, job.operation_id || '—'),
        badge(job.state || 'unknown', badgeToneForState(job.state)),
        badge(aliveLabel, aliveTone),
        `${job.stdout_bytes ?? 0} / ${job.stderr_bytes ?? 0} B`,
        action,
      ],
    };
  });
  children.push(
    renderResponsiveTable(
      'jobs-table-caption',
      'Principal-scoped durable local jobs',
      ['Job ID', 'Operation', 'State', 'Process', 'Stdout / Stderr', 'Logs'],
      rows,
    ),
  );
  if (data.selected_job_logs && (!selectedJobId || data.selected_job_logs.job_id === selectedJobId)) {
    const logs = data.selected_job_logs;
    const stdoutText = typeof logs.stdout === 'string' ? logs.stdout : (logs.stdout?.text || '');
    const stderrText = typeof logs.stderr === 'string' ? logs.stderr : (logs.stderr?.text || '');
    children.push(
      el(
        'div',
        {className: 'detail-panel'},
        el(
          'div',
          {className: 'section-header'},
          el('strong', null, `Redacted Logs: ${logs.job_id}`),
          el(
            'button',
            {
              type: 'button',
              onClick: () => {
                selectedJobId = null;
                if (snapshot) snapshot = {...snapshot, selected_job_logs: null};
                render();
              },
            },
            'Close',
          ),
        ),
        el('div', {className: 'card-sub'}, 'stdout'),
        el('pre', null, stdoutText || '(empty)'),
        el('div', {className: 'card-sub'}, 'stderr'),
        el('pre', null, stderrText || '(empty)'),
      ),
    );
  }
  return el('section', {className: 'section'}, ...children);
}

let titleGroupEl = null;
let cwdInputEl = null;
let refreshBtnEl = null;
let bodyEl = null;

function ensureShell() {
  if (!root || bodyEl) return;
  titleGroupEl = el('div', {className: 'title-group'});
  const cwdLabelEl = el(
    'label',
    {for: 'cwd-filter-input', className: 'sr-only'},
    'Workspace cwd filter',
  );
  cwdInputEl = el('input', {
    id: 'cwd-filter-input',
    type: 'text',
    placeholder: 'Workspace cwd filter (optional)',
    value: cwdFilter,
    onInput: (event) => {
      cwdFilter = event.target.value;
    },
    onKeydown: (event) => {
      if (event.key === 'Enter') {
        if (event.isComposing || event.keyCode === 229) return;
        event.preventDefault();
        if (hostCaps?.serverTools && !loading) {
          fetchDashboard();
        }
      }
    },
  });
  refreshBtnEl = el(
    'button',
    {
      type: 'button',
      hidden: true,
      onClick: () => fetchDashboard(),
    },
    'Refresh',
  );
  const controlsEl = el('div', {className: 'controls'}, cwdLabelEl, cwdInputEl, refreshBtnEl);
  const topbarEl = el('header', {className: 'topbar'}, titleGroupEl, controlsEl);
  bodyEl = el('div', {className: 'dashboard-body'});
  root.replaceChildren(el('main', {className: 'dashboard'}, topbarEl, bodyEl));
}

function render() {
  if (!root) return;
  ensureShell();

  titleGroupEl.replaceChildren(
    el('h1', null, 'MCP4ChatGPT Status & Tasks'),
    badge('Read-only', 'info'),
    snapshot?.fetched_at
      ? el('span', {className: 'meta-line'}, `Updated ${formatTime(snapshot.fetched_at)}`)
      : null,
  );

  if (cwdInputEl && document.activeElement !== cwdInputEl && cwdInputEl.value !== cwdFilter) {
    cwdInputEl.value = cwdFilter;
  }

  if (refreshBtnEl) {
    refreshBtnEl.hidden = !hostCaps?.serverTools;
    refreshBtnEl.disabled = loading;
    refreshBtnEl.textContent = loading ? 'Refreshing…' : 'Refresh';
  }

  const nodes = [];

  if (lastError) {
    const prefix = snapshot?.fetched_at
      ? `Stale data from ${formatTime(snapshot.fetched_at)} — refresh failed: `
      : 'Unable to load status: ';
    nodes.push(el('div', {className: 'notice', role: 'alert'}, `${prefix}${lastError}`));
  }
  if (actionMessage) {
    nodes.push(el('div', {className: 'notice info', role: 'status'}, actionMessage));
  }

  if (snapshot && (hostCaps?.updateModelContext || hostCaps?.message)) {
    const actions = [];
    if (hostCaps?.updateModelContext) {
      actions.push(el('button', {type: 'button', onClick: attachContext}, 'Attach snapshot to prompt'));
    }
    if (hostCaps?.message && hasAttentionItems(snapshot)) {
      actions.push(el('button', {type: 'button', onClick: askDiagnose}, 'Ask agent to diagnose'));
    }
    if (actions.length) {
      nodes.push(el('div', {className: 'action-bar'}, ...actions));
    }
  }

  if (!snapshot) {
    nodes.push(
      el(
        'section',
        {className: 'section'},
        el('div', {className: 'empty'}, loading ? 'Loading live status snapshot…' : 'Waiting for status_dashboard tool result…'),
      ),
    );
  } else {
    nodes.push(
      renderSummaryCards(snapshot),
      renderDownstreamSection(snapshot),
      renderCodingTasksSection(snapshot),
      renderJobsSection(snapshot),
    );
  }

  bodyEl.replaceChildren(...nodes);
}

const app = new App({name: 'MCP4ChatGPT Status Dashboard', version: '0.3.0'}, {});

// Register lifecycle handlers before connect() so no initial notification is missed.
app.ontoolinput = ({arguments: args}) => {
  cwdFilter = typeof args?.cwd === 'string' ? args.cwd : '';
  selectedTaskId = typeof args?.task_id === 'string' ? args.task_id : null;
  selectedJobId = typeof args?.job_id === 'string' ? args.job_id : null;
  actionMessage = null;
  lastError = null;
  if (cwdInputEl && (document.activeElement !== cwdInputEl || !document.hasFocus())) {
    cwdInputEl.value = cwdFilter;
  }
  loading = true;
  render();
};

app.ontoolresult = (result) => {
  loading = false;
  if (result?.isError) {
    const text = (result.content || []).find((c) => c?.type === 'text')?.text || 'Tool call failed.';
    lastError = text;
  } else if (result?.structuredContent) {
    snapshot = result.structuredContent;
    lastError = null;
  }
  render();
};

app.ontoolcancelled = () => {
  loading = false;
  lastError = 'Status request was cancelled.';
  render();
};

app.onhostcontextchanged = (ctx) => {
  applyTheme(ctx);
};

render();

async function init() {
  try {
    await app.connect();
    hostCaps = app.getHostCapabilities() || {};
    applyTheme(app.getHostContext());
    render();
  } catch (err) {
    lastError = `Failed to connect to host bridge: ${err instanceof Error ? err.message : String(err)}`;
    render();
  }
}

init();
