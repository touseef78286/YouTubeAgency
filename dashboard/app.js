(() => {
  const VIEW_META = {
    overview: {
      title: "Overview",
      subtitle: "Live database metrics, storage health, and recent activity",
    },
    "new-task": {
      title: "New Automation",
      subtitle: "Create a persistent task in the local queue",
    },
    tasks: {
      title: "Task Manager",
      subtitle: "Inspect queued tasks and manage lifecycle states",
    },
    discovery: {
      title: "Content Discovery",
      subtitle: "Search permitted CC-BY / public-domain sources and manage approved creators",
    },
    media: {
      title: "Media Library",
      subtitle: "FFprobe inspection, source authorization, and 9:16 Shorts exports",
    },
    logs: {
      title: "Activity Logs",
      subtitle: "Persistent system and task events from SQLite",
    },
    settings: {
      title: "Settings",
      subtitle: "Local configuration, storage limits, and phase roadmap",
    },
    publishing: {
      title: "Publishing Center",
      subtitle: "YouTube OAuth connection, owner approval queue, and upload history",
    },
    analytics: {
      title: "Analytics & Optimization",
      subtitle: "Real YouTube statistics, niche/duration breakdowns, and data-grounded insights",
    },
  };

  const state = {
    currentView: "overview",
    settings: null,
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  async function apiRequest(url, options = {}) {
    const response = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || `Request failed (${response.status})`);
    }
    return data;
  }

  function showToast(message, type = "ok") {
    const el = document.getElementById("toast-banner");
    el.textContent = message;
    el.className = `toast ${type}`;
    clearTimeout(el._timer);
    el._timer = setTimeout(() => {
      el.className = "toast hidden";
    }, 4500);
  }

  function setActiveView(viewName) {
    state.currentView = viewName;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    document.querySelectorAll(".view").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `view-${viewName}`);
    });
    const meta = VIEW_META[viewName] || { title: "YouTubeAgency", subtitle: "" };
    document.getElementById("view-title").textContent = meta.title;
    document.getElementById("view-subtitle").textContent = meta.subtitle;

    refreshActiveView();
  }

  function updateSourceFieldHints() {
    const type = document.getElementById("source-type").value;
    const label = document.getElementById("source-input-label");
    const input = document.getElementById("source-input");
    const help = document.getElementById("source-input-help");
    const copyRow = document.getElementById("task-copy-row");

    if (type === "url") {
      label.textContent = "Video URL";
      input.placeholder = "https://example.com/authorized-video";
      input.required = true;
      help.textContent = "Provide an http:// or https:// URL for an authorized video source.";
      copyRow.classList.add("hidden");
    } else if (type === "local_file") {
      label.textContent = "Local Video Path";
      input.placeholder = "T:\\YouTubeAgency\\0607.mp4";
      input.required = true;
      help.textContent = "Enter the local path to an authorized video file. Original files are never modified.";
      copyRow.classList.remove("hidden");
    } else {
      label.textContent = "Discovery Topic / Query";
      input.placeholder = "e.g. Creative Commons retro gaming highlights";
      input.required = false;
      help.textContent = "Discovery workflows are planned for Phase 7. Tasks created now are saved in the queue.";
      copyRow.classList.add("hidden");
    }
  }

  function updateInspectFieldHints() {
    const type = document.getElementById("inspect-source-type").value;
    const label = document.getElementById("inspect-source-label");
    const input = document.getElementById("inspect-source-value");
    const copyRow = document.getElementById("inspect-copy-row");
    if (type === "url") {
      label.textContent = "Video URL";
      input.placeholder = "https://example.com/authorized-video";
      copyRow.classList.add("hidden");
    } else {
      label.textContent = "Local File Path";
      input.placeholder = "T:\\YouTubeAgency\\0607.mp4";
      copyRow.classList.remove("hidden");
    }
  }

  function formatMediaMetadataSummary(source) {
    if (!source) return "—";
    if (source.validation_error) {
      return `<span class="accent-err">${escapeHtml(source.validation_error)}</span>`;
    }
    const m = source.media_metadata;
    if (!m) return `<span class="muted">Not inspected yet</span>`;
    if (source.source_type === "local_file") {
      const audio = m.has_audio ? `${m.audio_codec || "audio"}` : "no audio";
      const fps = m.fps ? `${m.fps} fps` : "? fps";
      return `${escapeHtml(m.width)}x${escapeHtml(m.height)} · ${escapeHtml(fps)} · ${escapeHtml(m.duration_seconds)}s · ${escapeHtml(m.video_codec)}/${escapeHtml(audio)}`;
    }
    if (source.source_type === "url") {
      const code = m.http_status ? `HTTP ${m.http_status}` : "Unchecked";
      return `${escapeHtml(code)}${m.content_type ? ` · ${escapeHtml(m.content_type)}` : ""}`;
    }
    return escapeHtml(m.note || "Pending");
  }

  async function loadHealth() {
    const dot = document.getElementById("health-dot");
    const label = document.getElementById("health-label");
    const disk = document.getElementById("disk-summary");
    try {
      const data = await apiRequest("/api/health");
      dot.className = data.status === "ok" ? "dot ok" : "dot err";
      label.textContent = `Backend ${data.status.toUpperCase()} (${data.server})`;
      if (data.storage && data.storage.available) {
        const warn = data.storage.low_disk_warning ? " · LOW SPACE" : "";
        disk.textContent = `Drive free: ${data.storage.free_gb} GB / ${data.storage.total_gb} GB${warn}`;
      } else {
        disk.textContent = "Drive space unavailable";
      }
    } catch (err) {
      dot.className = "dot err";
      label.textContent = "Backend unreachable";
      disk.textContent = err.message;
    }
  }

  async function loadSettings() {
    const data = await apiRequest("/api/settings");
    state.settings = data;

    const nicheSelect = document.getElementById("niche");
    const currentNiche = nicheSelect.value;
    const optionsHtml = data.settings.niches
      .map((n) => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`)
      .join("");
    nicheSelect.innerHTML = optionsHtml;
    const discNiche = document.getElementById("disc-niche");
    if (discNiche) discNiche.innerHTML = optionsHtml;
    if (currentNiche && data.settings.niches.includes(currentNiche)) {
      nicheSelect.value = currentNiche;
    }

    const kv = document.getElementById("settings-kv");
    const s = data.settings;
    const st = data.storage_status;
    kv.innerHTML = `
      <dt>Server Address</dt><dd><code>${escapeHtml(s.server.host)}:${escapeHtml(s.server.port)}</code></dd>
      <dt>Workspace Root</dt><dd><code>${escapeHtml(s.storage.workspace_root)}</code></dd>
      <dt>SQLite Database</dt><dd><code>${escapeHtml(s.storage.database_path)}</code></dd>
      <dt>Log File</dt><dd><code>${escapeHtml(s.storage.log_file)}</code></dd>
      <dt>Free Disk Space</dt><dd>${st.available ? `${escapeHtml(st.free_gb)} GB free of ${escapeHtml(st.total_gb)} GB` : "Unavailable"}</dd>
      <dt>Concurrency Limit</dt><dd>${escapeHtml(s.processing.max_concurrent_tasks)} task at a time</dd>
      <dt>Max Shorts / Task</dt><dd>${escapeHtml(s.processing.max_shorts_per_task)}</dd>
      <dt>Ollama Model</dt><dd>${escapeHtml(s.ai.ollama_model)} <span class="muted">(${escapeHtml(s.ai.status)})</span></dd>
      <dt>Whisper Model</dt><dd>${escapeHtml(s.ai.whisper_model)} <span class="muted">(${escapeHtml(s.ai.status)})</span></dd>
      <dt>FFmpeg / FFprobe</dt><dd>${escapeHtml(s.ffmpeg.status)}</dd>
      <dt>YouTube OAuth</dt><dd>${escapeHtml(s.youtube.status)} (approval required)</dd>
    `;

    const phasesEl = document.getElementById("phases-list");
    phasesEl.innerHTML = data.phases
      .map(
        (p) => `
          <div class="phase-row">
            <span><strong>Phase ${escapeHtml(p.phase)}:</strong> ${escapeHtml(p.name)}</span>
            <span class="badge badge-${escapeHtml(p.status)}">${escapeHtml(p.status)}</span>
          </div>
        `
      )
      .join("");

    const emailCfg = s.email || {};
    const toEl = document.getElementById("email-to");
    if (toEl) {
      toEl.value = emailCfg.approval_email_to || "";
      document.getElementById("email-smtp-user").value = emailCfg.smtp_user || "";
      document.getElementById("email-base-url").value = emailCfg.public_base_url || "http://127.0.0.1:8000";
      document.getElementById("email-pass-status").textContent = emailCfg.smtp_pass_configured ? "(configured)" : "(not set — outbox only)";
    }
  }

  async function loadOverview() {
    const [overview, tasksRes, logsRes] = await Promise.all([
      apiRequest("/api/overview"),
      apiRequest("/api/tasks?limit=5"),
      apiRequest("/api/logs?limit=6"),
    ]);

    const c = overview.counts;
    document.getElementById("stat-total").textContent = c.total;
    document.getElementById("stat-queued").textContent = c.queued;
    document.getElementById("stat-paused").textContent = c.paused;
    document.getElementById("stat-processing").textContent = c.processing;
    document.getElementById("stat-completed").textContent = c.completed;
    document.getElementById("stat-failed").textContent = c.failed;
    document.getElementById("stat-cancelled").textContent = c.cancelled;
    document.getElementById("stat-published").textContent = c.published;

    const recentTasksEl = document.getElementById("overview-recent-tasks");
    if (!tasksRes.tasks.length) {
      recentTasksEl.innerHTML = `<div class="muted">No tasks yet. Create one in New Automation.</div>`;
    } else {
      recentTasksEl.innerHTML = tasksRes.tasks
        .map(
          (t) => `
            <div class="compact-item">
              <div>
                <strong>#${escapeHtml(t.id)} · ${escapeHtml(t.title)}</strong>
                <div class="meta">${escapeHtml(t.niche)} · ${escapeHtml(t.requested_shorts)} Shorts · ${escapeHtml(t.source_type)}</div>
              </div>
              <span class="badge badge-${escapeHtml(t.status)}">${escapeHtml(t.status)}</span>
            </div>
          `
        )
        .join("");
    }

    const recentLogsEl = document.getElementById("overview-recent-logs");
    if (!logsRes.logs.length) {
      recentLogsEl.innerHTML = `<div class="muted">No activity logs recorded yet.</div>`;
    } else {
      recentLogsEl.innerHTML = logsRes.logs
        .map(
          (l) => `
            <div class="compact-item">
              <div>
                <strong>${escapeHtml(l.component)}</strong>: ${escapeHtml(l.message)}
                <div class="meta">${escapeHtml(l.created_at)}${l.task_id ? ` · Task #${escapeHtml(l.task_id)}` : ""}</div>
              </div>
              <span class="badge badge-${escapeHtml(l.level.toLowerCase())}">${escapeHtml(l.level)}</span>
            </div>
          `
        )
        .join("");
    }
  }

  function renderTaskActions(task) {
    const canPause = task.status === "queued";
    const canResume = task.status === "paused";
    const canCancel = ["queued", "paused", "processing"].includes(task.status);
    const canRetry = ["failed", "cancelled"].includes(task.status);

    return `
      <div class="action-row">
        <button class="btn btn-sm" data-action="details" data-id="${task.id}" type="button">Details</button>
        ${canPause ? `<button class="btn btn-sm" data-action="pause" data-id="${task.id}" type="button">Pause</button>` : ""}
        ${canResume ? `<button class="btn btn-sm btn-primary" data-action="resume" data-id="${task.id}" type="button">Resume</button>` : ""}
        ${canRetry ? `<button class="btn btn-sm btn-primary" data-action="retry" data-id="${task.id}" type="button">Retry</button>` : ""}
        ${canCancel ? `<button class="btn btn-sm btn-danger" data-action="cancel" data-id="${task.id}" type="button">Cancel</button>` : ""}
      </div>
    `;
  }

  async function loadTasks() {
    const statusFilter = document.getElementById("task-status-filter").value;
    const qs = statusFilter && statusFilter !== "all" ? `?status=${encodeURIComponent(statusFilter)}` : "";
    const data = await apiRequest(`/api/tasks${qs}`);

    document.getElementById("tasks-count-label").textContent = `${data.tasks.length} task${data.tasks.length === 1 ? "" : "s"}`;
    const tbody = document.getElementById("tasks-table-body");

    if (!data.tasks.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="muted">No matching tasks found.</td></tr>`;
      return;
    }

    tbody.innerHTML = data.tasks
      .map(
        (t) => `
          <tr>
            <td>#${escapeHtml(t.id)}</td>
            <td><strong>${escapeHtml(t.title)}</strong></td>
            <td>${escapeHtml(t.niche)}</td>
            <td><code>${escapeHtml(t.source_type)}</code></td>
            <td>${escapeHtml(t.requested_shorts)}</td>
            <td><span class="badge badge-${escapeHtml(t.status)}">${escapeHtml(t.status)}</span></td>
            <td>${escapeHtml(t.created_at)}</td>
            <td>${renderTaskActions(t)}</td>
          </tr>
        `
      )
      .join("");
  }

  async function loadLogs() {
    const level = document.getElementById("log-level-filter").value;
    const qs = level && level !== "ALL" ? `?level=${encodeURIComponent(level)}` : "";
    const data = await apiRequest(`/api/logs${qs}`);

    document.getElementById("logs-count-label").textContent = `${data.logs.length} entr${data.logs.length === 1 ? "y" : "ies"}`;
    const tbody = document.getElementById("logs-table-body");

    if (!data.logs.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="muted">No logs match the selected filter.</td></tr>`;
      return;
    }

    tbody.innerHTML = data.logs
      .map(
        (l) => `
          <tr>
            <td>#${escapeHtml(l.id)}</td>
            <td>${escapeHtml(l.created_at)}</td>
            <td><span class="badge badge-${escapeHtml(l.level.toLowerCase())}">${escapeHtml(l.level)}</span></td>
            <td>${escapeHtml(l.component)}</td>
            <td>${l.task_id ? `#${escapeHtml(l.task_id)}` : "—"}</td>
            <td>${escapeHtml(l.message)}</td>
          </tr>
        `
      )
      .join("");
  }

  function renderClipCard(c) {
    const sizeMb = c.file_size_bytes ? (c.file_size_bytes / (1024 * 1024)).toFixed(2) + " MB" : "—";
    const resText = c.width && c.height ? `${c.width}x${c.height}` : "—";
    const statusBadge = c.status === "completed" ? "completed" : c.status === "failed" ? "failed" : "processing";
    const thumbHtml = c.thumbnail_filename
      ? `<img src="/media/thumbnails/${encodeURIComponent(c.thumbnail_filename)}" alt="Thumbnail for clip #${escapeHtml(c.id)}" />`
      : `<span class="muted" style="font-size:0.75rem;">No thumb</span>`;
    const videoHtml =
      c.status === "completed" && c.output_filename
        ? `<video class="clip-video-player" controls preload="metadata" src="/media/exports/${encodeURIComponent(c.output_filename)}"></video>`
        : "";
    const srtLink =
      c.srt_filename
        ? ` · <a class="link-btn" href="/media/exports/${encodeURIComponent(c.srt_filename)}" target="_blank" rel="noopener">View SRT</a>`
        : "";

    return `
      <div class="clip-card">
        <div class="clip-preview-box">${thumbHtml}</div>
        <div class="clip-meta">
          <div class="moment-head">
            <strong>Short #${escapeHtml(c.id)} (Task #${escapeHtml(c.task_id)} · Moment #${escapeHtml(c.candidate_moment_id)})</strong>
            <span class="badge badge-${escapeHtml(statusBadge)}">${escapeHtml(c.status)}</span>
          </div>
          <div class="meta">
            ${escapeHtml(resText)} · ${escapeHtml(c.duration_seconds)}s · ${escapeHtml(sizeMb)} · ${c.captions_enabled ? "Captions ON" : "Captions OFF"}${srtLink}
          </div>
          ${c.error_message ? `<div class="accent-err" style="font-size:0.84rem;">${escapeHtml(c.error_message)}</div>` : ""}
          ${c.status === "completed" ? `<div><button class="btn btn-sm" data-clip-meta-id="${c.id}" type="button">Metadata (AI / Edit)</button></div>` : ""}
          ${videoHtml}
        </div>
      </div>
    `;
  }

  async function loadSources() {
    const valFilter = document.getElementById("source-val-filter").value;
    const authFilter = document.getElementById("source-auth-filter").value;
    const params = new URLSearchParams();
    if (valFilter && valFilter !== "all") params.set("validation_status", valFilter);
    if (authFilter && authFilter !== "all") params.set("authorization_status", authFilter);
    const qs = params.toString() ? `?${params.toString()}` : "";

    const [data, exportsData] = await Promise.all([
      apiRequest(`/api/sources${qs}`),
      apiRequest("/api/exports"),
    ]);
    const sources = data.sources || [];
    const incoming = data.incoming_files || [];
    const clips = exportsData.clips || [];

    document.getElementById("sources-count-label").textContent = `${sources.length} source${sources.length === 1 ? "" : "s"}`;
    const tbody = document.getElementById("sources-table-body");

    if (!sources.length) {
      tbody.innerHTML = `<tr><td colspan="9" class="muted">No source validation records found.</td></tr>`;
    } else {
      tbody.innerHTML = sources
        .map(
          (s) => `
            <tr>
              <td>#${escapeHtml(s.id)}</td>
              <td>${s.task_id ? `#${escapeHtml(s.task_id)}` : "—"}</td>
              <td><code>${escapeHtml(s.source_type)}</code></td>
              <td><code>${escapeHtml(s.source_value)}</code>${s.imported_path ? `<div class="meta">Copy: <code>${escapeHtml(s.imported_path)}</code></div>` : ""}</td>
              <td><span class="badge badge-${escapeHtml(s.validation_status)}">${escapeHtml(s.validation_status)}</span></td>
              <td><span class="badge badge-${escapeHtml(s.authorization_status)}">${escapeHtml(s.authorization_status)}</span>${s.license_or_permission_note ? `<div class="meta">${escapeHtml(s.license_or_permission_note)}</div>` : ""}</td>
              <td>${formatMediaMetadataSummary(s)}</td>
              <td>${s.verified_at ? escapeHtml(s.verified_at) : "—"}</td>
              <td>
                <button class="btn btn-sm" data-source-action="auth" data-source-id="${s.id}" data-auth="${escapeHtml(s.authorization_status)}" data-note="${escapeHtml(s.license_or_permission_note || "")}" type="button">Authorize / Edit</button>
              </td>
            </tr>
          `
        )
        .join("");
    }

    const incomingEl = document.getElementById("incoming-files-list");
    if (!incoming.length) {
      incomingEl.innerHTML = `<div class="muted">No files copied into <code>media\\incoming\\</code> yet.</div>`;
    } else {
      incomingEl.innerHTML = incoming
        .map((f) => {
          const mb = (f.size_bytes / (1024 * 1024)).toFixed(2);
          return `
            <div class="compact-item">
              <div>
                <strong>${escapeHtml(f.name)}</strong>
                <div class="meta">${escapeHtml(mb)} MB · ${escapeHtml(f.modified_at)}</div>
              </div>
              <code>${escapeHtml(f.path)}</code>
            </div>
          `;
        })
        .join("");
    }

    document.getElementById("exports-count-label").textContent = `${clips.length} clip${clips.length === 1 ? "" : "s"}`;
    const exportsEl = document.getElementById("exported-clips-list");
    if (!exportsEl) return;
    if (!clips.length) {
      exportsEl.innerHTML = `<div class="muted">No vertical Shorts rendered yet. Analyze a task and generate clips in Task Manager.</div>`;
    } else {
      exportsEl.innerHTML = clips.map(renderClipCard).join("");
    }
  }

  function formatSeconds(sec) {
    const val = Number(sec || 0);
    const mins = Math.floor(val / 60);
    const rem = (val % 60).toFixed(1).padStart(4, "0");
    return `${String(mins).padStart(2, "0")}:${rem}`;
  }

  let modalPollTimer = null;

  function stopModalPolling() {
    if (modalPollTimer) {
      clearTimeout(modalPollTimer);
      modalPollTimer = null;
    }
  }

  async function openTaskModal(taskId) {
    stopModalPolling();
    const [data, analysisData, clipsData] = await Promise.all([
      apiRequest(`/api/tasks/${taskId}`),
      apiRequest(`/api/tasks/${taskId}/analysis`),
      apiRequest(`/api/tasks/${taskId}/clips`),
    ]);
    const t = data.task;
    const s = data.source;
    const analysis = analysisData.analysis;
    const moments = analysisData.moments || [];
    const clips = clipsData.clips || [];
    const modal = document.getElementById("task-modal");
    document.getElementById("modal-title").textContent = `Task #${t.id} — ${t.title}`;

    const sourceHtml = s
      ? `
        <dl class="kv-list">
          <dt>Validation Status</dt><dd><span class="badge badge-${escapeHtml(s.validation_status)}">${escapeHtml(s.validation_status)}</span>${s.verified_at ? ` (${escapeHtml(s.verified_at)})` : ""}</dd>
          <dt>Authorization</dt><dd><span class="badge badge-${escapeHtml(s.authorization_status)}">${escapeHtml(s.authorization_status)}</span></dd>
          <dt>Permission Note</dt><dd>${s.license_or_permission_note ? escapeHtml(s.license_or_permission_note) : "<span class='muted'>None</span>"}</dd>
          <dt>Media Info</dt><dd>${formatMediaMetadataSummary(s)}</dd>
          ${s.imported_path ? `<dt>Incoming Copy</dt><dd><code>${escapeHtml(s.imported_path)}</code></dd>` : ""}
        </dl>
      `
      : `<div class="muted">No source record linked yet.</div>`;

    const allowedModels = (state.settings?.settings?.ai?.whisper_models_allowed) || ["tiny", "base", "small"];
    const defaultModel = (state.settings?.settings?.ai?.whisper_model) || "base";
    const modelOptionsHtml = allowedModels
      .map((m) => `<option value="${escapeHtml(m)}"${m === defaultModel ? " selected" : ""}>${escapeHtml(m)}</option>`)
      .join("");

    let analysisHtml = `<div class="muted">Not analyzed yet. Requires a valid, authorized local_file source.</div>`;
    if (analysis) {
      const momentsHtml = moments.length
        ? moments
            .map(
              (m) => `
                <div class="moment-card ${m.selected_flag ? "selected" : ""}">
                  <div class="moment-head">
                    <span><strong>${formatSeconds(m.start_seconds)} – ${formatSeconds(m.end_seconds)}</strong> (${escapeHtml(m.duration_seconds)}s) · Score: <strong>${escapeHtml(m.score)}</strong></span>
                    <button
                      class="btn btn-sm ${m.selected_flag ? "btn-primary" : ""}"
                      data-moment-id="${m.id}"
                      data-selected="${m.selected_flag ? "1" : "0"}"
                      type="button"
                    >${m.selected_flag ? "Selected for Phase 4" : "Select"}</button>
                  </div>
                  <div class="meta">${escapeHtml(m.selection_reason)}</div>
                  ${m.ai_score !== null && m.ai_score !== undefined ? `<div class="meta"><strong>AI Score (${escapeHtml(m.ai_model || "ollama")}): ${escapeHtml(m.ai_score)}</strong> — ${escapeHtml(m.ai_rationale || "")}</div>` : ""}
                  <div>${escapeHtml(m.excerpt)}</div>
                </div>
              `
            )
            .join("")
        : `<div class="muted">No candidate moments generated.</div>`;

      const segmentsHtml = (analysis.segments || []).length
        ? analysis.segments
            .map(
              (seg) => `
                <div class="seg-line">
                  <span class="seg-time">[${formatSeconds(seg.start)} - ${formatSeconds(seg.end)}]</span>
                  <span>${escapeHtml(seg.text)}</span>
                </div>
              `
            )
            .join("")
        : `<div class="muted">No speech segments transcribed.</div>`;

      analysisHtml = `
        <dl class="kv-list" style="margin-bottom: 10px;">
          <dt>Analysis Status</dt><dd><span class="badge badge-${escapeHtml(analysis.status === "completed" ? "completed" : analysis.status === "failed" ? "failed" : "processing")}">${escapeHtml(analysis.status)}</span> (Model: <code>${escapeHtml(analysis.model_name)}</code>${analysis.language ? ` · Lang: <code>${escapeHtml(analysis.language)}</code>` : ""})</dd>
          ${analysis.error_message ? `<dt>Analysis Error</dt><dd class="accent-err">${escapeHtml(analysis.error_message)}</dd>` : ""}
        </dl>
        ${
          analysis.status === "completed"
            ? `
              <div style="margin-bottom: 10px;">
                <div class="panel-header" style="margin-bottom: 6px;">
                  <strong style="font-size: 0.88rem;">Candidate Shorts Moments (${moments.length})</strong>
                  <button class="btn btn-sm" id="modal-ai-rank-btn" type="button">AI Re-Rank (Ollama)</button>
                </div>
                <div class="compact-list" id="modal-moments-list" style="margin-top: 6px;">${momentsHtml}</div>
              </div>
              <div>
                <strong style="font-size: 0.88rem;">Timestamped Transcript (${(analysis.segments || []).length} segments)</strong>
                <div class="transcript-box" style="margin-top: 6px;">${segmentsHtml}</div>
              </div>
            `
            : `<div class="muted">Analysis is currently running in the background (${escapeHtml(t.progress)}%)...</div>`
        }
      `;
    }

    const logsHtml = data.logs.length
      ? data.logs
          .map(
            (l) => `
              <div class="compact-item">
                <div>
                  <strong>${escapeHtml(l.component)}</strong>: ${escapeHtml(l.message)}
                  <div class="meta">${escapeHtml(l.created_at)}</div>
                </div>
                <span class="badge badge-${escapeHtml(l.level.toLowerCase())}">${escapeHtml(l.level)}</span>
              </div>
            `
          )
          .join("")
      : `<div class="muted">No logs recorded for this task.</div>`;

    const isRunning = analysis && analysis.status === "running";
    const isRendering = clips.some((c) => c.status === "rendering");
    const clipsHtml = clips.length
      ? `<div class="clips-grid">${clips.map(renderClipCard).join("")}</div>`
      : `<div class="muted">No vertical Shorts rendered for this task yet.</div>`;

    document.getElementById("modal-body").innerHTML = `
      <div class="panel-header" style="background: var(--surface-2); padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border); margin-bottom: 4px;">
        <div>
          <strong>One-Click Autopilot</strong>
          <div class="meta">Download &rarr; Whisper &rarr; AI Hook Rank &rarr; 1080x1920 Captions &rarr; YT Metadata</div>
        </div>
        <button class="btn btn-primary" id="modal-autopilot-btn" type="button" ${t.status === "processing" || t.status === "cancelled" ? "disabled" : ""}>Run Full Autopilot</button>
      </div>
      <dl class="kv-list">
        <dt>Status</dt><dd><span class="badge badge-${escapeHtml(t.status)}">${escapeHtml(t.status)}</span> (Progress: ${escapeHtml(t.progress)}%)</dd>
        <dt>Niche</dt><dd>${escapeHtml(t.niche)}</dd>
        <dt>Source Type</dt><dd><code>${escapeHtml(t.source_type)}</code></dd>
        <dt>Source Input</dt><dd><code>${escapeHtml(t.source_input)}</code></dd>
        <dt>Requested Shorts</dt><dd>${escapeHtml(t.requested_shorts)}</dd>
        <dt>Scheduled Upload</dt><dd>${t.scheduled_publish_at ? escapeHtml(t.scheduled_publish_at) : "<span class='muted'>Immediate when approved</span>"}</dd>
        <dt>Instruction</dt><dd>${escapeHtml(t.instruction)}</dd>
        <dt>Created At</dt><dd>${escapeHtml(t.created_at)}</dd>
        <dt>Updated At</dt><dd>${escapeHtml(t.updated_at)}</dd>
        ${t.error_message ? `<dt>Error</dt><dd class="accent-err">${escapeHtml(t.error_message)}</dd>` : ""}
      </dl>
      <div>
        <div class="panel-header" style="margin-bottom: 8px;">
          <h3 style="margin: 0; font-size: 0.95rem;">Source Validation &amp; Metadata (Phase 2)</h3>
          <button class="btn btn-sm btn-primary" id="modal-validate-source-btn" data-task-id="${t.id}" type="button">Run Validation / FFprobe</button>
        </div>
        ${sourceHtml}
      </div>
      <div>
        <div class="panel-header" style="margin-bottom: 8px; flex-wrap: wrap; gap: 8px;">
          <h3 style="margin: 0; font-size: 0.95rem;">Video Analysis &amp; Transcript (Phase 3)</h3>
          <div style="display: flex; gap: 8px; align-items: center;">
            <select id="modal-whisper-model" style="background: var(--surface-2); border: 1px solid var(--border); color: var(--text); border-radius: 6px; padding: 4px 8px; font-size: 0.82rem;">
              ${modelOptionsHtml}
            </select>
            <button class="btn btn-sm btn-primary" id="modal-analyze-btn" type="button" ${isRunning || isRendering ? "disabled" : ""}>${isRunning ? "Analyzing..." : "Analyze Audio (Whisper)"}</button>
          </div>
        </div>
        ${analysisHtml}
      </div>
      <div>
        <div class="panel-header" style="margin-bottom: 8px; flex-wrap: wrap; gap: 8px;">
          <h3 style="margin: 0; font-size: 0.95rem;">Exported 9:16 Shorts (Phase 4)</h3>
          <div style="display: flex; gap: 10px; align-items: center;">
            <label class="checkbox-row" style="font-size: 0.82rem;">
              <input id="modal-captions-enabled" type="checkbox" checked />
              <span>Burn Subtitles (SRT)</span>
            </label>
            <button class="btn btn-sm btn-primary" id="modal-clip-btn" type="button" ${isRunning || isRendering ? "disabled" : ""}>${isRendering ? "Rendering..." : "Generate Selected Shorts"}</button>
          </div>
        </div>
        ${clipsHtml}
      </div>
      <div>
        <h3 style="margin: 0 0 8px; font-size: 0.95rem;">Task Activity Logs</h3>
        <div class="compact-list">${logsHtml}</div>
      </div>
    `;

    document.getElementById("modal-autopilot-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        await apiRequest(`/api/tasks/${t.id}/autopilot`, { method: "POST", body: "{}" });
        showToast(`Autopilot pipeline started for task #${t.id}.`, "ok");
        await openTaskModal(t.id);
        await refreshActiveView();
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
      }
    });

    document.getElementById("modal-validate-source-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await apiRequest(`/api/tasks/${t.id}/validate-source`, {
          method: "POST",
          body: "{}",
        });
        showToast(`Source #${res.source.id} validation: ${res.source.validation_status}.`, res.source.validation_status === "valid" ? "ok" : "err");
        await openTaskModal(t.id);
        await refreshActiveView();
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
      }
    });

    document.getElementById("modal-analyze-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const modelName = document.getElementById("modal-whisper-model").value;
        await apiRequest(`/api/tasks/${t.id}/analyze`, {
          method: "POST",
          body: JSON.stringify({ model_name: modelName }),
        });
        showToast(`Whisper analysis started (${modelName}).`, "ok");
        await openTaskModal(t.id);
        await refreshActiveView();
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
      }
    });

    const momentsList = document.getElementById("modal-moments-list");
    if (momentsList) {
      momentsList.addEventListener("click", async (e) => {
        const btn = e.target.closest("button[data-moment-id]");
        if (!btn) return;
        const momentId = btn.dataset.momentId;
        const nextSelected = btn.dataset.selected !== "1";
        btn.disabled = true;
        try {
          await apiRequest(`/api/moments/${momentId}/select`, {
            method: "POST",
            body: JSON.stringify({ selected: nextSelected }),
          });
          await openTaskModal(t.id);
        } catch (err) {
          showToast(err.message, "err");
          btn.disabled = false;
        }
      });
    }

    const aiRankBtn = document.getElementById("modal-ai-rank-btn");
    if (aiRankBtn) {
      aiRankBtn.addEventListener("click", async () => {
        aiRankBtn.disabled = true;
        aiRankBtn.textContent = "Ranking...";
        try {
          const res = await apiRequest(`/api/tasks/${t.id}/ai-rank`, {
            method: "POST",
            body: JSON.stringify({ apply_selection: true }),
          });
          showToast(`AI re-ranked ${res.moments.length} moment(s) using ${res.model_used}.`, "ok");
          await openTaskModal(t.id);
        } catch (err) {
          showToast(err.message, "err");
          aiRankBtn.disabled = false;
          aiRankBtn.textContent = "AI Re-Rank (Ollama)";
        }
      });
    }

    document.getElementById("modal-clip-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const captionsEnabled = document.getElementById("modal-captions-enabled").checked;
        await apiRequest(`/api/tasks/${t.id}/clip`, {
          method: "POST",
          body: JSON.stringify({ captions_enabled: captionsEnabled }),
        });
        showToast("9:16 Short rendering started.", "ok");
        await openTaskModal(t.id);
        await refreshActiveView();
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
      }
    });

    modal.classList.remove("hidden");
    if (isRunning || isRendering || t.status === "processing") {
      modalPollTimer = setTimeout(() => {
        if (!modal.classList.contains("hidden")) {
          openTaskModal(t.id).catch(() => {});
        }
      }, 2000);
    }
  }

  async function handleTaskAction(taskId, action) {
    if (action === "details") {
      await openTaskModal(taskId);
      return;
    }
    const res = await apiRequest(`/api/tasks/${taskId}/${action}`, { method: "POST", body: "{}" });
    showToast(`Task #${res.task.id} is now ${res.task.status}.`, "ok");
    await refreshActiveView();
  }

  async function loadPublishing() {
    const data = await apiRequest("/api/publishing");
    const yt = data.youtube || {};
    const items = data.items || [];

    const kv = document.getElementById("yt-status-kv");
    kv.innerHTML = `
      <dt>Client Secret</dt><dd>${yt.client_secret_present ? `<span class="badge badge-authorized">Present</span>` : `<span class="badge badge-unverified">Missing (config/youtube_client_secret.json)</span>`}</dd>
      <dt>Connection</dt><dd>${yt.connected ? `<span class="badge badge-authorized">Connected</span>` : `<span class="badge badge-unverified">Not Connected</span>`}</dd>
      <dt>Channel</dt><dd>${yt.channel_title ? `${escapeHtml(yt.channel_title)} (<code>${escapeHtml(yt.channel_id || "")}</code>)` : "—"}</dd>
      <dt>Quota Info</dt><dd class="muted">${escapeHtml(yt.quota_note || "")}</dd>
      ${yt.error ? `<dt>Notice</dt><dd class="accent-warn">${escapeHtml(yt.error)}</dd>` : ""}
    `;
    document.getElementById("yt-connect-btn").disabled = !yt.client_secret_present;
    document.getElementById("yt-disconnect-btn").disabled = !yt.connected;

    const queueItems = items.filter((i) => i.upload_status !== "uploaded");
    const uploadedItems = items.filter((i) => i.upload_status === "uploaded");

    document.getElementById("pub-queue-count").textContent = `${queueItems.length} clip${queueItems.length === 1 ? "" : "s"}`;
    const queueEl = document.getElementById("pub-queue-list");
    if (!queueItems.length) {
      queueEl.innerHTML = `<div class="muted">No completed Shorts awaiting approval or upload.</div>`;
    } else {
      queueEl.innerHTML = queueItems
        .map((it) => {
          const thumbHtml = it.thumbnail_filename
            ? `<img src="/media/thumbnails/${encodeURIComponent(it.thumbnail_filename)}" alt="Thumb" />`
            : `<span class="muted">No thumb</span>`;
          const canPublish = it.approval_status === "approved" && yt.connected;
          return `
            <div class="clip-card">
              <div class="clip-preview-box">${thumbHtml}</div>
              <div class="clip-meta">
                <div class="moment-head">
                  <strong>Clip #${escapeHtml(it.clip_id)} · ${escapeHtml(it.meta_title || "(No metadata title yet)")}</strong>
                  <span class="badge badge-${escapeHtml(it.approval_status === "approved" ? "authorized" : it.approval_status === "rejected" ? "rejected" : "pending")}">${escapeHtml(it.approval_status)}</span>
                </div>
                <div class="meta">Task #${escapeHtml(it.task_id)} (${escapeHtml(it.niche)}) · ${escapeHtml(it.width)}x${escapeHtml(it.height)} · ${escapeHtml(it.duration_seconds)}s · Status: <strong>${escapeHtml(it.effective_status || it.upload_status)}</strong> (${escapeHtml(it.privacy_status)})</div>
                <div class="meta">Schedule: ${it.scheduled_publish_at ? escapeHtml(it.scheduled_publish_at) : "Immediate when approved"} · Email: ${it.email_sent_at ? `Sent (${escapeHtml(it.email_sent_at)})` : "Not sent"}</div>
                ${it.meta_description ? `<div class="meta">${escapeHtml(it.meta_description)}</div>` : ""}
                ${(it.meta_hashtags || []).length ? `<div class="meta"><code>${escapeHtml(it.meta_hashtags.join(" "))}</code></div>` : ""}
                ${it.output_filename ? `<video class="clip-video-player" controls preload="metadata" src="/media/exports/${encodeURIComponent(it.output_filename)}" style="margin-top:4px;"></video>` : ""}
                ${it.error_message ? `<div class="accent-err" style="font-size:0.84rem;">${escapeHtml(it.error_message)}</div>` : ""}
                <div class="action-row" style="margin-top:4px; align-items:center;">
                  <select data-pub-privacy="${it.clip_id}" style="background:var(--surface);border:1px solid var(--border);color:var(--text);border-radius:6px;padding:3px 7px;font-size:0.8rem;">
                    <option value="private"${it.privacy_status === "private" ? " selected" : ""}>private</option>
                    <option value="unlisted"${it.privacy_status === "unlisted" ? " selected" : ""}>unlisted</option>
                    <option value="public"${it.privacy_status === "public" ? " selected" : ""}>public</option>
                  </select>
                  <button class="btn btn-sm" data-clip-meta-id="${it.clip_id}" type="button">Metadata</button>
                  <button class="btn btn-sm btn-primary" data-pub-action="approve" data-clip-id="${it.clip_id}" type="button">Approve</button>
                  <button class="btn btn-sm btn-danger" data-pub-action="reject" data-clip-id="${it.clip_id}" type="button">Reject</button>
                  <button class="btn btn-sm btn-primary" data-pub-action="publish" data-clip-id="${it.clip_id}" type="button" ${canPublish ? "" : "disabled"}>Upload to YouTube</button>
                  ${it.upload_id ? `<button class="btn btn-sm" data-email-upload-id="${it.upload_id}" type="button">Send Approval Email</button>` : ""}
                  ${it.approve_token ? `<button class="btn btn-sm" data-copy-token="${escapeHtml(it.approve_token)}" data-copy-action="approve" type="button">Copy Approve Link</button>` : ""}
                  ${it.reject_token ? `<button class="btn btn-sm" data-copy-token="${escapeHtml(it.reject_token)}" data-copy-action="reject" type="button">Copy Reject Link</button>` : ""}
                </div>
              </div>
            </div>
          `;
        })
        .join("");
    }

    document.getElementById("pub-history-count").textContent = `${uploadedItems.length} uploaded`;
    const histEl = document.getElementById("pub-history-list");
    if (!uploadedItems.length) {
      histEl.innerHTML = `<div class="muted">No videos uploaded to YouTube yet.</div>`;
    } else {
      histEl.innerHTML = uploadedItems
        .map(
          (it) => `
            <div class="compact-item">
              <div>
                <strong>Clip #${escapeHtml(it.clip_id)} · ${escapeHtml(it.meta_title || it.task_title)}</strong>
                <div class="meta">Video ID: <code>${escapeHtml(it.youtube_video_id)}</code> · Privacy: ${escapeHtml(it.privacy_status)} · Uploaded: ${escapeHtml(it.uploaded_at || "")}</div>
              </div>
              <a class="btn btn-sm btn-primary" href="${escapeHtml(it.youtube_url)}" target="_blank" rel="noopener">Open Short</a>
            </div>
          `
        )
        .join("");
    }
  }

  async function loadDiscovery() {
    const [resData, creatorsData] = await Promise.all([
      apiRequest("/api/discovery/results?review_status=candidate"),
      apiRequest("/api/discovery/creators"),
    ]);
    const results = resData.results || [];
    const creators = creatorsData.creators || [];

    document.getElementById("disc-results-count").textContent = `${results.length} candidate${results.length === 1 ? "" : "s"}`;
    const listEl = document.getElementById("disc-results-list");
    if (!results.length) {
      listEl.innerHTML = `<div class="muted">No discovery candidates yet. Run a permitted search above.</div>`;
    } else {
      listEl.innerHTML = results
        .map(
          (r) => `
            <div class="compact-item">
              <div>
                <strong>${escapeHtml(r.title)}</strong>
                <div class="meta">
                  <span class="badge badge-info">${escapeHtml(r.provider)}</span>
                  <span class="badge badge-authorized">${escapeHtml(r.license_type)}</span>
                  · ${escapeHtml(r.channel_name)} · Score: ${escapeHtml(r.relevance_score)}
                </div>
                <div class="meta">${escapeHtml(r.attribution_text)}</div>
              </div>
              <div class="action-row">
                <button class="btn btn-sm btn-primary" data-disc-action="promote" data-disc-id="${r.id}" type="button">Import as Task</button>
                <button class="btn btn-sm btn-danger" data-disc-action="dismiss" data-disc-id="${r.id}" type="button">Dismiss</button>
              </div>
            </div>
          `
        )
        .join("");
    }

    const creatorsEl = document.getElementById("creators-list");
    if (!creators.length) {
      creatorsEl.innerHTML = `<div class="muted">No approved creators added yet.</div>`;
    } else {
      creatorsEl.innerHTML = creators
        .map(
          (c) => `
            <div class="compact-item">
              <div>
                <strong>${escapeHtml(c.channel_or_creator_name)}</strong> (${escapeHtml(c.platform)})
                <div class="meta">${escapeHtml(c.permission_type)} · ${escapeHtml(c.permission_note)}</div>
                <div class="meta"><code>${escapeHtml(c.channel_url_or_id)}</code></div>
              </div>
              <button class="btn btn-sm btn-danger" data-creator-del="${c.id}" type="button">Remove</button>
            </div>
          `
        )
        .join("");
    }
  }

  async function loadAnalytics() {
    const data = await apiRequest("/api/analytics");
    const s = data.summary || {};
    document.getElementById("analytics-stats-grid").innerHTML = `
      <div class="stat-card"><span class="stat-label">Total Tasks</span><strong class="stat-value">${escapeHtml(s.total_tasks || 0)}</strong></div>
      <div class="stat-card"><span class="stat-label">Rendered Shorts</span><strong class="stat-value">${escapeHtml(s.completed_clips || 0)}</strong></div>
      <div class="stat-card"><span class="stat-label">Published Videos</span><strong class="stat-value accent-ok">${escapeHtml(s.published_videos || 0)}</strong></div>
      <div class="stat-card"><span class="stat-label">Total Views</span><strong class="stat-value accent-info">${escapeHtml(s.total_views || 0)}</strong></div>
      <div class="stat-card"><span class="stat-label">Total Likes</span><strong class="stat-value">${escapeHtml(s.total_likes || 0)}</strong></div>
      <div class="stat-card"><span class="stat-label">Total Comments</span><strong class="stat-value">${escapeHtml(s.total_comments || 0)}</strong></div>
    `;

    const nicheBody = document.getElementById("analytics-niche-body");
    const niches = data.by_niche || [];
    nicheBody.innerHTML = niches.length
      ? niches
          .map(
            (n) => `
              <tr>
                <td><strong>${escapeHtml(n.niche)}</strong></td>
                <td>${escapeHtml(n.tasks_count)}</td>
                <td>${escapeHtml(n.clips_count)}</td>
                <td>${escapeHtml(n.published_count)}</td>
                <td>${escapeHtml(n.views)}</td>
                <td>${escapeHtml(n.likes)}</td>
              </tr>
            `
          )
          .join("")
      : `<tr><td colspan="6" class="muted">No niche data yet.</td></tr>`;

    const durBody = document.getElementById("analytics-duration-body");
    durBody.innerHTML = (data.by_duration || [])
      .map(
        (d) => `
          <tr>
            <td><code>${escapeHtml(d.bucket)}</code></td>
            <td>${escapeHtml(d.clips_count)}</td>
            <td>${escapeHtml(d.views)}</td>
            <td>${escapeHtml(d.likes)}</td>
          </tr>
        `
      )
      .join("");

    const recsEl = document.getElementById("analytics-recs-list");
    const recs = data.recommendations || [];
    recsEl.innerHTML = recs.length
      ? recs
          .map(
            (r) => `
              <div class="compact-item">
                <div>
                  <span class="badge badge-info">${escapeHtml(r.scope_type)}</span>
                  <strong>${escapeHtml(r.scope_key)}</strong>: ${escapeHtml(r.recommendation_text)}
                </div>
              </div>
            `
          )
          .join("")
      : `<div class="muted">Click Refresh Insights to generate recommendations from your real pipeline data.</div>`;
  }

  async function refreshActiveView() {
    await loadHealth();
    try {
      if (state.currentView === "overview") await loadOverview();
      else if (state.currentView === "tasks") await loadTasks();
      else if (state.currentView === "discovery") await loadDiscovery();
      else if (state.currentView === "media") await loadSources();
      else if (state.currentView === "publishing") await loadPublishing();
      else if (state.currentView === "analytics") await loadAnalytics();
      else if (state.currentView === "logs") await loadLogs();
      else if (state.currentView === "settings" || state.currentView === "new-task") await loadSettings();
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  function initEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => setActiveView(btn.dataset.view));
    });

    document.querySelectorAll("[data-jump]").forEach((btn) => {
      btn.addEventListener("click", () => setActiveView(btn.dataset.jump));
    });

    document.getElementById("quick-new-btn").addEventListener("click", () => setActiveView("new-task"));
    document.getElementById("refresh-btn").addEventListener("click", () => refreshActiveView());
    document.getElementById("sync-state-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await apiRequest("/api/sync", { method: "POST", body: "{}" });
        showToast(
          `Synced: ${res.completed_clips_checked} clips, ${res.metadata_backfilled} metadata, ${res.uploads_queued} queued, ${res.temp_cleaned} temp cleaned.`,
          "ok"
        );
        await refreshActiveView();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });
    document.getElementById("source-type").addEventListener("change", updateSourceFieldHints);
    document.getElementById("inspect-source-type").addEventListener("change", updateInspectFieldHints);
    document.getElementById("task-status-filter").addEventListener("change", () => loadTasks().catch((e) => showToast(e.message, "err")));
    document.getElementById("log-level-filter").addEventListener("change", () => loadLogs().catch((e) => showToast(e.message, "err")));
    document.getElementById("source-val-filter").addEventListener("change", () => loadSources().catch((e) => showToast(e.message, "err")));
    document.getElementById("source-auth-filter").addEventListener("change", () => loadSources().catch((e) => showToast(e.message, "err")));

    document.getElementById("modal-close-btn").addEventListener("click", () => {
      stopModalPolling();
      document.getElementById("task-modal").classList.add("hidden");
    });

    document.getElementById("task-modal").addEventListener("click", (e) => {
      if (e.target.id === "task-modal") {
        stopModalPolling();
        e.currentTarget.classList.add("hidden");
      }
    });

    document.getElementById("auth-modal-close-btn").addEventListener("click", () => {
      document.getElementById("auth-modal").classList.add("hidden");
    });

    document.getElementById("auth-modal").addEventListener("click", (e) => {
      if (e.target.id === "auth-modal") {
        e.currentTarget.classList.add("hidden");
      }
    });

    async function openMetadataModal(clipId) {
      const modal = document.getElementById("metadata-modal");
      document.getElementById("meta-clip-id").value = clipId;
      document.getElementById("meta-modal-title").textContent = `Clip #${clipId} Metadata (Phase 5)`;
      const data = await apiRequest(`/api/clips/${clipId}/metadata`);
      const m = data.metadata;
      const statusEl = document.getElementById("meta-status-label");
      if (m) {
        statusEl.textContent = `Model: ${m.model_used}${m.owner_edited_flag ? " · Owner Edited" : " · AI Generated"}`;
        document.getElementById("meta-title").value = m.title || "";
        document.getElementById("meta-description").value = m.description || "";
        document.getElementById("meta-hashtags").value = (m.hashtags || []).join(", ");
        document.getElementById("meta-keywords").value = (m.keywords || []).join(", ");
        document.getElementById("meta-category").value = m.suggested_category || "Entertainment";
        document.getElementById("meta-pinned").value = m.pinned_comment || "";
      } else {
        statusEl.textContent = "No metadata generated yet. Click Generate with Ollama or fill manually.";
        document.getElementById("meta-edit-form").reset();
        document.getElementById("meta-clip-id").value = clipId;
      }
      modal.classList.remove("hidden");
    }

    document.body.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-clip-meta-id]");
      if (!btn) return;
      openMetadataModal(btn.dataset.clipMetaId).catch((err) => showToast(err.message, "err"));
    });

    document.getElementById("meta-modal-close-btn").addEventListener("click", () => {
      document.getElementById("metadata-modal").classList.add("hidden");
    });

    document.getElementById("metadata-modal").addEventListener("click", (e) => {
      if (e.target.id === "metadata-modal") {
        e.currentTarget.classList.add("hidden");
      }
    });

    document.getElementById("meta-generate-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      const clipId = document.getElementById("meta-clip-id").value;
      btn.disabled = true;
      btn.textContent = "Generating...";
      try {
        await apiRequest(`/api/clips/${clipId}/metadata`, { method: "POST", body: "{}" });
        showToast(`Generated metadata for Clip #${clipId}.`, "ok");
        await openMetadataModal(clipId);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "Generate with Ollama";
      }
    });

    document.getElementById("yt-connect-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        await apiRequest("/api/youtube/connect", { method: "POST", body: "{}" });
        showToast("Connected to YouTube.", "ok");
        await loadPublishing();
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
      }
    });

    document.getElementById("yt-disconnect-btn").addEventListener("click", async () => {
      try {
        await apiRequest("/api/youtube/disconnect", { method: "POST", body: "{}" });
        showToast("Disconnected YouTube token.", "ok");
        await loadPublishing();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("pub-run-scheduler-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await apiRequest("/api/scheduler/run", { method: "POST", body: "{}" });
        showToast(res.note || "Scheduler run complete.", "ok");
        await loadPublishing();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("pub-queue-list").addEventListener("click", async (e) => {
      const emailBtn = e.target.closest("button[data-email-upload-id]");
      if (emailBtn) {
        emailBtn.disabled = true;
        try {
          const res = await apiRequest(`/api/approvals/${emailBtn.dataset.emailUploadId}/email-notify`, {
            method: "POST",
            body: "{}",
          });
          showToast(
            res.smtp_sent ? "Approval email sent via SMTP." : `Outbox preview saved (${res.outbox_html}).`,
            "ok"
          );
          await loadPublishing();
        } catch (err) {
          showToast(err.message, "err");
          emailBtn.disabled = false;
        }
        return;
      }

      const copyBtn = e.target.closest("button[data-copy-token]");
      if (copyBtn) {
        const url = `${window.location.origin}/api/approvals/action?token=${encodeURIComponent(copyBtn.dataset.copyToken)}&action=${encodeURIComponent(copyBtn.dataset.copyAction)}`;
        if (navigator.clipboard) {
          await navigator.clipboard.writeText(url).catch(() => {});
        }
        showToast(`Copied ${copyBtn.dataset.copyAction} link.`, "ok");
        return;
      }

      const btn = e.target.closest("button[data-pub-action]");
      if (!btn) return;
      const clipId = btn.dataset.clipId;
      const action = btn.dataset.pubAction;
      btn.disabled = true;
      try {
        let body = {};
        if (action === "approve") {
          const sel = document.querySelector(`select[data-pub-privacy="${clipId}"]`);
          body = { privacy_status: sel ? sel.value : "private" };
        }
        await apiRequest(`/api/clips/${clipId}/${action}`, {
          method: "POST",
          body: JSON.stringify(body),
        });
        showToast(`Clip #${clipId} ${action} succeeded.`, "ok");
        await loadPublishing();
        await loadOverview().catch(() => {});
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
      }
    });

    document.getElementById("discovery-search-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = document.getElementById("disc-search-btn");
      btn.disabled = true;
      try {
        const res = await apiRequest("/api/discovery/search", {
          method: "POST",
          body: JSON.stringify({
            query: document.getElementById("disc-query").value,
            niche: document.getElementById("disc-niche").value,
          }),
        });
        showToast(`Discovery found ${res.inserted_count} new candidate(s).`, "ok");
        await loadDiscovery();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("creator-add-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await apiRequest("/api/discovery/creators", {
          method: "POST",
          body: JSON.stringify({
            platform: document.getElementById("creator-platform").value,
            channel_or_creator_name: document.getElementById("creator-name").value,
            channel_url_or_id: document.getElementById("creator-url").value,
            permission_type: document.getElementById("creator-perm-type").value,
            permission_note: document.getElementById("creator-perm-note").value,
          }),
        });
        e.target.reset();
        showToast("Added approved creator.", "ok");
        await loadDiscovery();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("disc-results-list").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-disc-action]");
      if (!btn) return;
      const id = btn.dataset.discId;
      const action = btn.dataset.discAction;
      btn.disabled = true;
      try {
        await apiRequest(`/api/discovery/results/${id}/${action}`, {
          method: "POST",
          body: JSON.stringify(action === "promote" ? { requested_shorts: 3, download_now: false } : {}),
        });
        showToast(`Discovery #${id} ${action}d.`, "ok");
        await loadDiscovery();
      } catch (err) {
        showToast(err.message, "err");
        btn.disabled = false;
      }
    });

    document.getElementById("creators-list").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-creator-del]");
      if (!btn) return;
      try {
        await apiRequest(`/api/discovery/creators/${btn.dataset.creatorDel}`, { method: "DELETE" });
        showToast("Removed approved creator.", "ok");
        await loadDiscovery();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("email-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await apiRequest("/api/email/settings", {
          method: "PUT",
          body: JSON.stringify({
            approval_email_to: document.getElementById("email-to").value,
            smtp_user: document.getElementById("email-smtp-user").value,
            smtp_pass: document.getElementById("email-smtp-pass").value,
            public_base_url: document.getElementById("email-base-url").value,
          }),
        });
        document.getElementById("email-smtp-pass").value = "";
        showToast("Saved email approval settings.", "ok");
        await loadSettings();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("email-test-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await apiRequest("/api/email/test", { method: "POST", body: "{}" });
        showToast(
          res.smtp_sent
            ? `Test email sent to ${res.recipient}.`
            : `Outbox preview saved (${res.smtp_status}): ${res.outbox_html}`,
          "ok"
        );
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("analytics-sync-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await apiRequest("/api/analytics/sync", { method: "POST", body: "{}" });
        showToast(res.note || "Analytics sync completed.", "ok");
        await loadAnalytics();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("analytics-opt-btn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        await apiRequest("/api/analytics/optimize", { method: "POST", body: "{}" });
        showToast("Updated optimization recommendations.", "ok");
        await loadAnalytics();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("meta-edit-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const clipId = document.getElementById("meta-clip-id").value;
      const saveBtn = document.getElementById("meta-save-btn");
      saveBtn.disabled = true;
      try {
        await apiRequest(`/api/clips/${clipId}/metadata`, {
          method: "PUT",
          body: JSON.stringify({
            title: document.getElementById("meta-title").value,
            description: document.getElementById("meta-description").value,
            hashtags: document.getElementById("meta-hashtags").value,
            keywords: document.getElementById("meta-keywords").value,
            suggested_category: document.getElementById("meta-category").value,
            pinned_comment: document.getElementById("meta-pinned").value,
          }),
        });
        showToast(`Saved metadata edits for Clip #${clipId}.`, "ok");
        await openMetadataModal(clipId);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        saveBtn.disabled = false;
      }
    });

    document.getElementById("tasks-table-body").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-action]");
      if (!btn) return;
      handleTaskAction(btn.dataset.id, btn.dataset.action).catch((err) => showToast(err.message, "err"));
    });

    document.getElementById("sources-table-body").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-source-action='auth']");
      if (!btn) return;
      document.getElementById("auth-source-id").value = btn.dataset.sourceId;
      document.getElementById("auth-modal-status").value = btn.dataset.auth || "unverified";
      document.getElementById("auth-modal-note").value = btn.dataset.note || "";
      document.getElementById("auth-modal").classList.remove("hidden");
    });

    document.getElementById("auth-update-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const sourceId = document.getElementById("auth-source-id").value;
      try {
        const res = await apiRequest(`/api/sources/${sourceId}/authorization`, {
          method: "POST",
          body: JSON.stringify({
            authorization_status: document.getElementById("auth-modal-status").value,
            license_or_permission_note: document.getElementById("auth-modal-note").value,
          }),
        });
        document.getElementById("auth-modal").classList.add("hidden");
        showToast(`Source #${res.source.id} authorization updated to ${res.source.authorization_status}.`, "ok");
        await loadSources();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    document.getElementById("validate-source-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = document.getElementById("inspect-submit-btn");
      btn.disabled = true;
      try {
        const type = document.getElementById("inspect-source-type").value;
        const res = await apiRequest("/api/sources/validate", {
          method: "POST",
          body: JSON.stringify({
            source_type: type,
            source_value: document.getElementById("inspect-source-value").value,
            authorization_status: document.getElementById("inspect-auth-status").value,
            license_or_permission_note: document.getElementById("inspect-license-note").value,
            copy_to_incoming: type === "local_file" && document.getElementById("inspect-copy-incoming").checked,
          }),
        });
        const ok = res.source.validation_status === "valid";
        showToast(
          `Source #${res.source.id} recorded (${res.source.validation_status}).`,
          ok ? "ok" : "err"
        );
        await loadSources();
        await loadHealth();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById("create-task-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const submitBtn = document.getElementById("submit-task-btn");
      submitBtn.disabled = true;
      try {
        const sourceType = document.getElementById("source-type").value;
          const rawSched = document.getElementById("task-schedule-at").value;
          const scheduledIso = rawSched ? new Date(rawSched).toISOString() : null;
          const payload = {
          source_type: sourceType,
          source_input: document.getElementById("source-input").value,
          niche: document.getElementById("niche").value,
          instruction: document.getElementById("instruction").value,
          title: document.getElementById("task-title").value,
          requested_shorts: Number(document.getElementById("requested-shorts").value),
          scheduled_publish_at: scheduledIso,
          authorization_status: document.getElementById("task-auth-status").value,
          license_or_permission_note: document.getElementById("task-license-note").value,
          validate_source: document.getElementById("task-validate-now").checked,
          copy_to_incoming: sourceType === "local_file" && document.getElementById("task-copy-incoming").checked,
          autopilot: document.getElementById("task-autopilot").checked,
        };
        const res = await apiRequest("/api/tasks", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        e.target.reset();
        updateSourceFieldHints();
        showToast(`Task #${res.task.id} created and queued.`, "ok");
        setActiveView("tasks");
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        submitBtn.disabled = false;
      }
    });
  }

  async function boot() {
    initEvents();
    updateSourceFieldHints();
    updateInspectFieldHints();
    await loadSettings().catch((err) => showToast(err.message, "err"));
    await refreshActiveView();
  }

  boot();
})();
