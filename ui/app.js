(function () {
  "use strict";

  const state = {
    overview: null,
    ruleScope: "Global",
    ruleProjectPath: "",
    ruleData: null,
    inspectData: null,
    lastLogSeq: 0,
    logLines: [],
    wasRunning: false,
    pollTimer: null,
    modalResolver: null,
    bindTargetDir: "",
    settingsDirty: false,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(message, type = "info") {
    const box = $("#toast-container");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    box.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 4200);
  }

  function confirmModal(title, message) {
    return new Promise((resolve) => {
      $("#modal-title").textContent = title;
      $("#modal-message").textContent = message;
      $("#modal-backdrop").classList.remove("hidden");
      state.modalResolver = resolve;
    });
  }

  function closeModal(result) {
    $("#modal-backdrop").classList.add("hidden");
    if (state.modalResolver) {
      const r = state.modalResolver;
      state.modalResolver = null;
      r(result);
    }
  }

  function api() {
    if (!window.pywebview || !window.pywebview.api) {
      throw new Error("pywebview API 尚未就绪");
    }
    return window.pywebview.api;
  }

  function switchTab(tabName) {
    $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
    if (tabName === "rules") {
      loadRules();
    }
  }

  function appendLogs(entries) {
    if (!entries || !entries.length) return;
    for (const e of entries) {
      state.logLines.push(`[${e.time}] ${e.message}`);
    }
    if (state.logLines.length > 800) {
      state.logLines = state.logLines.slice(-800);
    }
    const text = state.logLines.join("\n");
    const drawer = $("#drawer-log-view");
    const full = $("#full-log-view");
    drawer.textContent = text;
    full.textContent = text;
    drawer.scrollTop = drawer.scrollHeight;
    full.scrollTop = full.scrollHeight;
  }

  async function pollTaskState() {
    try {
      const st = await api().get_task_state(state.lastLogSeq);
      if (st.last_seq > state.lastLogSeq) {
        state.lastLogSeq = st.last_seq;
        appendLogs(st.logs);
      }

      const dot = $("#activity-dot");
      const text = $("#activity-text");
      dot.className = `status-dot ${st.status}`;
      if (st.running) {
        text.textContent = `执行中：${st.name} ...`;
      } else if (st.status === "done") {
        text.textContent = `已完成：${st.name}`;
      } else if (st.status === "error") {
        text.textContent = `失败：${st.name} — ${st.error}`;
      } else {
        text.textContent = "就绪";
      }

      if (state.wasRunning && !st.running) {
        state.wasRunning = false;
        if (st.status === "done") {
          if (st.result && Array.isArray(st.result.skipped) && st.result.skipped.length > 0) {
            toast(`已完成但有跳过项：${st.result.skipped.join("；")}`, "warn");
          } else {
            toast(`完成：${st.name}`, "success");
          }
          if (st.name.startsWith("解析 GitHub 仓库") && st.result && st.result.candidates) {
            state.inspectData = st.result;
            renderInspectPanel();
          }
        } else if (st.status === "error") {
          toast(`失败：${st.error}`, "error");
        }
        await refreshOverview(false);
        if ($("#tab-rules").classList.contains("active")) {
          await loadRules();
        }
      } else if (st.running) {
        state.wasRunning = true;
      }
    } catch (_err) {
      // Ignore transient poll errors while closing
    }
  }

  function handleTaskStart(res, openDrawer = true) {
    if (!res || !res.ok) {
      toast((res && res.error) || "无法启动任务", "error");
      return false;
    }
    state.wasRunning = true;
    if (openDrawer) {
      $("#drawer-log-view").classList.remove("hidden");
    }
    pollTaskState();
    return true;
  }

  // ---- Rendering ----

  function renderOverview(data) {
    state.overview = data;
    $("#app-version-label").textContent = `v${data.app.version}`;

    const c = data.client;
    $("#stat-client-ver").textContent = c.installed ? `v${c.version || "未知"}` : "未检测到";
    $("#stat-client-run").textContent = c.installed
      ? c.running
        ? `运行中（PID: ${c.pids.slice(0, 3).join(", ")}${c.pids.length > 3 ? "..." : ""}）`
        : "未运行"
      : "请在“设置”中手动指定安装目录";
    $("#sidebar-client-status").textContent = c.installed
      ? `客户端 v${c.version || "?"} · ${c.running ? "运行中" : "已停止"}`
      : "未检测到 Antigravity";

    const p = data.proxy;
    if (p.mode === "none") {
      $("#stat-proxy-port").textContent = "直连";
      $("#stat-proxy-meta").textContent = "已在设置中关闭代理";
    } else if (p.mode === "custom" && p.custom_proxy) {
      $("#stat-proxy-port").textContent = "自定义";
      $("#stat-proxy-meta").textContent = p.custom_proxy;
    } else if (p.detected_socks_port) {
      $("#stat-proxy-port").textContent = `127.0.0.1:${p.detected_socks_port}`;
      $("#stat-proxy-meta").textContent = "SOCKS5 已通过 Google 连通检测";
    } else {
      $("#stat-proxy-port").textContent = "未探测到";
      $("#stat-proxy-meta").textContent = "可开启本地代理后点击重新探测";
    }

    $("#stat-cn-status").textContent = c.localized ? "已汉化" : "未汉化";
    if (c.cn_patch && c.cn_patch.is_match) {
      $("#stat-cn-meta").textContent = `本地补丁 v${c.cn_patch.version} 与客户端匹配`;
    } else if (c.cn_patch) {
      $("#stat-cn-meta").textContent = `本地补丁 v${c.cn_patch.version}，客户端 v${c.version || "?"}`;
    } else {
      $("#stat-cn-meta").textContent = c.has_clean_backup ? "存在纯净原版备份" : "尚未下载预制汉化包";
    }

    $("#stat-plugins-count").textContent = String(data.installed_plugins.length);
    $("#nav-installed-count").textContent = String(data.installed_plugins.length);
    if (data.updates_count > 0) {
      $("#nav-updates-badge").textContent = String(data.updates_count);
      $("#nav-updates-badge").classList.remove("hidden");
      $("#stat-updates-meta").textContent = `发现 ${data.updates_count} 项可更新`;
    } else {
      $("#nav-updates-badge").classList.add("hidden");
      $("#stat-updates-meta").textContent = "当前已知组件均为最新状态";
    }

    const envGrid = $("#dash-env-grid");
    const toolItems = [
      { name: "Node.js", val: data.tools.node, note: "可选（汉化仓库官方脚本或 MCP 插件需要）" },
      { name: "Python", val: data.tools.python, note: "可选（仅运行外部 Python 脚本时需要）" },
      { name: "Git", val: data.tools.git, note: "非必需（本软件已内置免 Git ZIP 下载）" },
    ];
    envGrid.innerHTML = toolItems
      .map(
        (t) => `
      <div class="env-item">
        <div class="env-name">
          <span>${esc(t.name)}</span>
          <span class="badge ${t.val ? "badge-success" : "badge-muted"}">${t.val ? "已就绪" : "未安装"}</span>
        </div>
        <div class="env-val">${esc(t.val || t.note)}</div>
      </div>`
      )
      .join("");

    renderFeeds(data.feeds);
    renderBuiltinPlugins(data.builtins);
    renderCustomPlugins(data.custom_items);
    renderInstalledPlugins(data.installed_plugins);
    renderBackups(data.backups);
    applySettingsToForm(data.settings);
  }

  function renderFeeds(feeds) {
    const container = $("#feeds-container");
    if (!feeds || !feeds.length) {
      container.innerHTML = `<div class="empty-state">尚未导入外部 JSON 推荐清单。你可以粘贴社区维护的 <code>catalog.json</code> 链接或导入本地 JSON 文件（格式参考项目根目录的 <code>catalog.example.json</code>）。</div>`;
      return;
    }
    const kindLabels = {
      auto: "自动识别",
      native_plugin: "原生插件",
      skill: "Skill 技能",
      rule: "规则 (.md)",
      script_repo: "脚本仓库",
    };
    container.innerHTML = feeds
      .map((feed) => {
        const itemsHtml = (feed.plugins || [])
          .map((item) => {
            const tagsHtml = (item.tags || [])
              .map((t) => `<span class="badge badge-muted">${esc(t)}</span>`)
              .join("");
            const inspectTarget = item.rel_path
              ? `https://github.com/${item.repo}/tree/${item.branch || "main"}/${item.rel_path}`
              : item.repo;
            return `
            <div class="plugin-row">
              <div class="plugin-row-left">
                <div class="plugin-info">
                  <div class="plugin-title-line">
                    <span class="plugin-name">${esc(item.name)}</span>
                    <span class="badge badge-accent">${esc(kindLabels[item.kind] || item.kind)}</span>
                    ${tagsHtml}
                  </div>
                  <div class="plugin-desc">${esc(item.description || "无描述")}</div>
                  <div class="plugin-meta">
                    <span>仓库：<code>${esc(item.repo)}${item.branch ? "@" + esc(item.branch) : ""}</code></span>
                    ${item.author ? `<span>作者：${esc(item.author)}</span>` : ""}
                  </div>
                </div>
              </div>
              <div class="plugin-actions">
                <button class="btn btn-ghost btn-sm btn-inspect-shortcut" data-url="${esc(inspectTarget)}">检视</button>
                <button class="btn btn-primary btn-sm btn-install-feed-item" data-feed="${esc(feed.id)}" data-entry="${esc(item.id)}">安装</button>
              </div>
            </div>`;
          })
          .join("");

        return `
        <div class="status-box" style="margin-bottom:0">
          <div class="card-header" style="margin-bottom:10px">
            <div>
              <strong>${esc(feed.name)}</strong>
              <span class="badge badge-muted">${feed.source_type === "url" ? "远程订阅" : "本地文件"}</span>
              <span class="hint">共 ${(feed.plugins || []).length} 项 · ${esc(feed.description || feed.source_ref)}</span>
            </div>
            <div class="btn-group">
              <button class="btn btn-ghost btn-xs btn-refresh-feed" data-feed="${esc(feed.id)}">刷新清单</button>
              <button class="btn btn-danger-outline btn-xs btn-delete-feed" data-feed="${esc(feed.id)}" data-name="${esc(feed.name)}">移除</button>
            </div>
          </div>
          <div class="plugin-list">${itemsHtml}</div>
        </div>`;
      })
      .join("");
  }

  function renderBuiltinPlugins(items) {
    const container = $("#builtin-plugin-list");
    container.innerHTML = items
      .map((item) => {
        const shouldCheck = Boolean(item.update_available || !item.installed);
        const btnLabel = !item.installed ? "下载" : item.update_available ? "更新" : "重装";
        const forceFlag = item.installed && !item.update_available ? "1" : "0";
        const updBadge = item.update_available
          ? `<span class="badge badge-danger">有更新</span>`
          : item.installed
          ? `<span class="badge badge-success">已就绪</span>`
          : `<span class="badge badge-muted">未下载</span>`;

        return `
        <div class="plugin-row">
          <div class="plugin-row-left">
            <input type="checkbox" class="chk-plugin-item" value="${esc(item.id)}" ${shouldCheck ? "checked" : ""} />
            <div class="plugin-info">
              <div class="plugin-title-line">
                <span class="plugin-name">${esc(item.name)}</span>
                <span class="badge badge-warn">客户端补丁</span>
                ${updBadge}
              </div>
              <div class="plugin-desc">${esc(item.description)}</div>
              <div class="plugin-meta">
                <span>仓库：<code>${esc(item.repo)}</code></span>
                <span>本地：<code>${esc(item.local_version)}</code></span>
                ${item.remote_version ? `<span>远端：<code>${esc(item.remote_version)}</code></span>` : ""}
                <span>状态：${esc(item.detail)}</span>
              </div>
            </div>
          </div>
          <div class="plugin-actions">
            <button class="btn btn-secondary btn-sm btn-install-one" data-id="${esc(item.id)}" data-force="${forceFlag}">${btnLabel}</button>
          </div>
        </div>`;
      })
      .join("");
    const allBuiltinsChecked = items.length > 0 && items.every((item) => Boolean(item.update_available || !item.installed));
    const selAllBuiltin = $("#chk-select-all-builtin");
    if (selAllBuiltin) selAllBuiltin.checked = allBuiltinsChecked;
  }

  function renderCustomPlugins(items) {
    const container = $("#custom-plugin-list");
    const selAllCustom = $("#chk-select-all-custom");
    if (!items || !items.length) {
      if (selAllCustom) selAllCustom.checked = false;
      container.innerHTML = `<div class="empty-state">还没有从 GitHub 或外部清单安装的自定义插件、规则或脚本。在上方输入任意 GitHub 地址点击“解析仓库”即可开始。</div>`;
      return;
    }
    const kindLabels = {
      native_plugin: "原生插件",
      skill: "Skill 技能",
      rule: "规则预设",
      script_repo: "脚本仓库",
    };
    container.innerHTML = items
      .map((item) => {
        const shouldCheck = Boolean(item.update_available);
        const btnLabel = item.update_available ? "更新" : "重装";
        const forceFlag = item.update_available ? "0" : "1";
        const updBadge = item.update_available
          ? `<span class="badge badge-danger">有新提交</span>`
          : `<span class="badge badge-success">已同步</span>`;
        const scriptsHtml =
          item.scripts_detected && item.scripts_detected.length
            ? `<div class="tag-row" style="margin-top:6px">${item.scripts_detected
                .slice(0, 6)
                .map(
                  (s) =>
                    `<button class="btn btn-ghost btn-xs btn-run-script" data-dir="${esc(item.install_path)}" data-script="${esc(s)}" title="在新终端窗口运行该脚本">▶ ${esc(s)}</button>`
                )
                .join("")}</div>`
            : "";

        return `
        <div class="plugin-row">
          <div class="plugin-row-left">
            <input type="checkbox" class="chk-plugin-item" value="${esc(item.id)}" ${shouldCheck ? "checked" : ""} />
            <div class="plugin-info">
              <div class="plugin-title-line">
                <span class="plugin-name">${esc(item.name)}</span>
                <span class="badge badge-accent">${esc(kindLabels[item.kind] || item.kind)}</span>
                ${updBadge}
              </div>
              <div class="plugin-desc">${esc(item.description || item.install_path)}</div>
              <div class="plugin-meta">
                <span>仓库：<code>${esc(item.repo)}@${esc(item.branch)}</code></span>
                <span>本地：<code>${esc((item.installed_sha || "").slice(0, 7) || "--")}</code></span>
                ${item.last_remote_sha ? `<span>远端：<code>${esc(item.last_remote_sha.slice(0, 7))}</code></span>` : ""}
              </div>
              ${scriptsHtml}
            </div>
          </div>
          <div class="plugin-actions">
            <button class="btn btn-ghost btn-sm btn-open-path" data-path="${esc(item.install_path)}">打开目录</button>
            <button class="btn btn-secondary btn-sm btn-install-one" data-id="${esc(item.id)}" data-force="${forceFlag}">${btnLabel}</button>
            <button class="btn btn-danger-outline btn-sm btn-uninstall" data-id="${esc(item.id)}" data-name="${esc(item.name)}">卸载</button>
          </div>
        </div>`;
      })
      .join("");
    if (selAllCustom) {
      selAllCustom.checked = items.length > 0 && items.every((item) => Boolean(item.update_available));
    }
  }

  function renderInspectPanel() {
    const panel = $("#github-inspect-panel");
    const info = state.inspectData;
    if (!info) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");
    const kindLabels = {
      native_plugin: "原生插件",
      skill: "Skill 技能",
      rule: "规则 (.md)",
      script_repo: "脚本仓库",
      script: "单脚本",
    };

    panel.innerHTML = `
      <div class="inspect-summary">
        <div>
          <strong>${esc(info.repo)}</strong>
          <span class="badge badge-muted">${esc(info.branch)} @ ${esc(info.commit_sha.slice(0, 7))}</span>
          <span class="hint">★ ${info.stars} · 共 ${info.candidates.length} 项 · ${esc(info.description || "无简介")}</span>
        </div>
        <div class="btn-group">
          <button class="btn btn-ghost btn-sm" id="btn-close-inspect">收起</button>
          <button class="btn btn-primary btn-sm" id="btn-confirm-github-install">安装勾选项目</button>
        </div>
      </div>
      <div class="input-row" style="margin-bottom:10px">
        <input type="text" id="inspect-filter-input" class="text-input" placeholder="搜索文件名或目录（例如：google、skill、plugin...）" />
        <span class="hint" id="inspect-filter-count"></span>
      </div>
      <div id="inspect-candidate-list" class="plugin-list inspect-scroll"></div>
    `;

    function drawFiltered() {
      const q = ($("#inspect-filter-input").value || "").trim().toLowerCase();
      const matched = [];
      info.candidates.forEach((c, idx) => {
        const hay = `${c.display_name || ""} ${c.name || ""} ${c.rel_path || ""} ${c.description || ""}`.toLowerCase();
        if (!q || hay.includes(q)) {
          matched.push({ c, idx });
        }
      });
      const selectedCount = info.candidates.filter((c) => c.selected).length;
      $("#inspect-filter-count").textContent = `显示 ${matched.length} / ${info.candidates.length} 项（已勾选 ${selectedCount}）`;

      const listEl = $("#inspect-candidate-list");
      if (!matched.length) {
        listEl.innerHTML = `<div class="empty-state">没有匹配 “${esc(q)}” 的候选项。</div>`;
        return;
      }
      listEl.innerHTML = matched
        .map(
          ({ c, idx }) => `
        <div class="plugin-row">
          <div class="plugin-row-left">
            <input type="checkbox" class="chk-inspect-cand" data-idx="${idx}" ${c.selected ? "checked" : ""} />
            <div class="plugin-info">
              <div class="plugin-title-line">
                <span class="plugin-name">${esc(c.display_name)}</span>
                <span class="badge badge-accent">${esc(kindLabels[c.kind] || c.kind)}</span>
                <span class="badge badge-muted">v${esc(c.version || "")}</span>
              </div>
              <div class="plugin-desc">${esc(c.description)}</div>
              <div class="plugin-meta">
                <span>保存名：<code>${esc(c.name)}</code></span>
                ${c.rel_path ? `<span>仓内路径：<code>${esc(c.rel_path)}</code></span>` : ""}
              </div>
            </div>
          </div>
        </div>`
        )
        .join("");

      listEl.querySelectorAll(".chk-inspect-cand").forEach((chk) => {
        chk.addEventListener("change", (ev) => {
          const idx = Number(ev.target.dataset.idx);
          info.candidates[idx].selected = ev.target.checked;
          const cnt = info.candidates.filter((x) => x.selected).length;
          $("#inspect-filter-count").textContent = `显示 ${matched.length} / ${info.candidates.length} 项（已勾选 ${cnt}）`;
        });
      });
    }

    $("#inspect-filter-input").addEventListener("input", drawFiltered);
    drawFiltered();

    $("#btn-close-inspect").onclick = () => {
      state.inspectData = null;
      panel.classList.add("hidden");
    };
    $("#btn-confirm-github-install").onclick = async () => {
      const selected = info.candidates.filter((c) => c.selected);
      if (!selected.length) {
        toast("请至少勾选一个要安装的项目。", "warn");
        return;
      }
      const res = await api().install_from_github_selection(info.repo, info.branch, selected);
      handleTaskStart(res);
    };
  }

  function renderInstalledPlugins(list) {
    const grid = $("#installed-plugin-grid");
    if (!list || !list.length) {
      grid.innerHTML = `<div class="empty-state">当前 <code>~/.gemini/config/plugins</code> 目录下暂无已安装插件。</div>`;
      return;
    }
    grid.innerHTML = list
      .map((p) => {
        const tags = [];
        if (p.skills.length) tags.push(`<span class="badge badge-accent">Skills ×${p.skills.length}</span>`);
        if (p.agents.length) tags.push(`<span class="badge badge-accent">Agents ×${p.agents.length}</span>`);
        if (p.sidecars.length) tags.push(`<span class="badge badge-warn">Sidecars ×${p.sidecars.length}</span>`);
        if (p.has_rules) tags.push(`<span class="badge badge-muted">Rules</span>`);
        if (p.has_hooks) tags.push(`<span class="badge badge-muted">Hooks</span>`);
        if (p.has_mcp) tags.push(`<span class="badge badge-muted">MCP</span>`);

        return `
        <div class="installed-card">
          <div class="plugin-title-line">
            <span class="plugin-name">${esc(p.display_name)}</span>
            ${p.version ? `<span class="badge badge-muted">v${esc(p.version)}</span>` : ""}
            <span class="badge ${p.managed ? "badge-success" : "badge-muted"}">${esc(p.source_tag)}</span>
          </div>
          <div class="plugin-desc">${esc(p.description || "无描述")}</div>
          <div class="plugin-meta">
            <span>目录：<code>${esc(p.dir)}</code></span>
            ${p.author ? `<span>作者：${esc(p.author)}</span>` : ""}
          </div>
          <div class="tag-row">${tags.join("") || `<span class="badge badge-muted">无附加组件</span>`}</div>
          <div class="btn-group" style="margin-top:auto;padding-top:6px">
            <button class="btn btn-ghost btn-sm btn-open-path" data-path="${esc(p.path)}">打开目录</button>
            <button class="btn btn-secondary btn-sm btn-bind-github" data-dir="${esc(p.dir)}">${p.managed ? "修改绑定" : "绑定 GitHub 仓库"}</button>
            ${p.managed ? `<button class="btn btn-ghost btn-sm btn-unbind-github" data-dir="${esc(p.dir)}" data-name="${esc(p.display_name)}">解绑</button>` : ""}
            <button class="btn btn-danger-outline btn-sm btn-uninstall" data-id="plugindir:${esc(p.dir)}" data-name="${esc(p.display_name)}">卸载插件</button>
          </div>
        </div>`;
      })
      .join("");
  }

  function renderBackups(backups) {
    const el = $("#backups-list");
    if (!backups || !backups.length) {
      el.innerHTML = `<div class="empty-state">暂无修复备份记录。执行修复前会自动生成带 SHA256 校验的备份。</div>`;
      return;
    }
    el.innerHTML = backups
      .map(
        (b) => `
      <div class="simple-row">
        <code>${esc(b.name)}</code>
        <button class="btn btn-ghost btn-xs btn-open-path" data-path="${esc(b.path)}">打开</button>
      </div>`
      )
      .join("");
  }

  function updateTokenBadge(savedToken, isDirty = false) {
    const badge = $("#github-token-status-badge");
    if (!badge) return;
    if (isDirty) {
      badge.className = "badge badge-warn";
      badge.textContent = "有未保存更改";
      return;
    }
    const tok = (savedToken || "").trim();
    if (tok) {
      const masked = tok.length <= 10 ? `${tok.slice(0, 2)}****` : `${tok.slice(0, 6)}...${tok.slice(-4)}`;
      badge.className = "badge badge-success";
      badge.textContent = `已保存 (${masked})`;
    } else {
      badge.className = "badge badge-muted";
      badge.textContent = "未配置（匿名）";
    }
  }

  function applySettingsToForm(s, force = false) {
    if (!s) return;
    if (s.theme) {
      document.documentElement.setAttribute("data-theme", s.theme);
    }
    if (!force && state.settingsDirty) {
      return;
    }
    $("#set-proxy-mode").value = s.proxy_mode || "auto";
    $("#set-custom-proxy").value = s.custom_proxy || "";
    $("#set-preferred-port").value = s.preferred_socks_port || 0;
    $("#set-github-token").value = s.github_token || "";
    $("#set-agy-dir").value = s.antigravity_dir || "";
    $("#set-plugins-dir").value = s.plugins_dir || "";
    $("#set-scratch-dir").value = s.scratch_dir || "";
    $("#chk-repair-cdp").checked = s.enable_cdp_args !== false;
    updateTokenBadge(s.github_token || "", false);
  }

  async function loadRules() {
    const res = await api().get_rules(state.ruleScope, state.ruleProjectPath);
    if (!res.ok) {
      $("#rule-status-box").innerHTML = `<span style="color:var(--danger)">${esc(res.error)}</span>`;
      return;
    }
    const d = res.data;
    state.ruleData = d;
    $("#rule-status-box").innerHTML = `
      <div><strong>作用域：</strong>${esc(d.scope)} &nbsp;|&nbsp; <strong>当前识别状态：</strong><span class="badge badge-accent">${esc(d.active_kind)}</span></div>
      <div style="margin-top:4px"><strong>主规则路径：</strong><code>${esc(d.target)}</code></div>
      ${d.state ? `<div style="margin-top:4px;color:var(--text-muted)">上次备份：<code>${esc(d.state.LastBackup)}</code> · 首次备份：<code>${esc(d.state.FirstBackup)}</code></div>` : `<div style="margin-top:4px;color:var(--text-muted)">尚无本工具创建的备份记录</div>`}
    `;

    const warnBox = $("#rule-warnings-box");
    if (d.warnings && d.warnings.length) {
      warnBox.classList.remove("hidden");
      warnBox.innerHTML = d.warnings.map((w) => `<div>⚠ ${esc(w)}</div>`).join("");
    } else {
      warnBox.classList.add("hidden");
    }

    const listEl = $("#rule-presets-list");
    if (!d.presets || !d.presets.length) {
      listEl.innerHTML = `<div class="empty-state">当前没有已导入的规则预设。点击右上角“导入本地 .md 规则”，或在“插件与 GitHub 导入”中贴入 GitHub 规则链接即可添加。</div>`;
      return;
    }
    listEl.innerHTML = d.presets
      .map(
        (p) => `
      <div class="plugin-row">
        <div class="plugin-row-left">
          <div class="plugin-info">
            <div class="plugin-title-line">
              <span class="plugin-name">${esc(p.name)}</span>
              <span class="badge badge-muted">${esc(p.source)}</span>
            </div>
            <div class="plugin-meta">
              <span>文件：<code>${esc(p.filename)}</code></span>
              ${p.sha256 ? `<span>SHA256：<code>${esc(p.sha256.slice(0, 16))}...</code></span>` : ""}
            </div>
          </div>
        </div>
        <div class="plugin-actions">
          <button class="btn btn-primary btn-sm btn-apply-preset" data-id="${esc(p.id)}">应用此规则</button>
          <button class="btn btn-danger-outline btn-sm btn-delete-preset" data-id="${esc(p.id)}" data-name="${esc(p.name)}">移除</button>
        </div>
      </div>`
      )
      .join("");
  }

  async function refreshOverview(probeProxy = false) {
    try {
      const data = await api().get_overview(probeProxy);
      renderOverview(data);
    } catch (err) {
      toast(`刷新状态失败：${err.message || err}`, "error");
    }
  }

  // ---- Event Wiring ----

  function bindEvents() {
    $$(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    $$(".quick-tile").forEach((tile) => {
      tile.addEventListener("click", () => switchTab(tile.dataset.jump));
    });

    $("#btn-refresh-all").addEventListener("click", () => refreshOverview(false));
    $("#btn-theme-toggle").addEventListener("click", async () => {
      const cur = document.documentElement.getAttribute("data-theme") || "dark";
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      await api().update_settings({ theme: next });
    });

    $("#activity-toggle").addEventListener("click", () => {
      $("#drawer-log-view").classList.toggle("hidden");
    });

    $("#modal-cancel").addEventListener("click", () => closeModal(false));
    $("#modal-confirm").addEventListener("click", () => closeModal(true));

    function openBindModal(dirName) {
      const plugins = (state.overview && state.overview.installed_plugins) || [];
      const p = plugins.find((x) => x.dir === dirName);
      if (!p) return;
      state.bindTargetDir = p.dir;
      $("#bind-modal-sub").textContent = `目标插件：${p.display_name}（目录：${p.dir}）。绑定后将显示在“我已安装的 GitHub 插件与脚本”中参与更新检查。`;

      const warn = $("#bind-modal-warn");
      if (p.has_pet_root) {
        warn.textContent = "⚠ 检测到 .pet_root（外部源码/虚拟环境链接）。绑定后可安全追踪新提交，但若直接点“更新”覆盖插件目录可能会影响外部环境链接，请谨慎覆写。";
        warn.classList.remove("hidden");
      } else {
        warn.classList.add("hidden");
      }

      const hint = $("#bind-prefill-hint");
      if (p.bound_repo) {
        $("#bind-repo-input").value = p.bound_repo;
        $("#bind-branch-input").value = p.bound_branch || "";
        $("#bind-relpath-input").value = p.bound_rel_path || "";
        hint.textContent = "当前编辑已有绑定记录。";
        hint.classList.remove("hidden");
      } else if (p.repository && p.repository.toLowerCase().includes("github.com")) {
        $("#bind-repo-input").value = p.repository;
        $("#bind-branch-input").value = "";
        $("#bind-relpath-input").value = "";
        hint.textContent = "已从 plugin.json 预填仓库地址，请确认分支和仓内子目录是否正确（若是多插件合集或官方市场插件请谨慎绑定）。";
        hint.classList.remove("hidden");
      } else {
        $("#bind-repo-input").value = "";
        $("#bind-branch-input").value = "";
        $("#bind-relpath-input").value = "";
        hint.classList.add("hidden");
      }

      $("#bind-mark-latest").checked = true;
      $("#bind-modal-unbind").classList.toggle("hidden", !p.managed);
      $("#bind-modal-backdrop").classList.remove("hidden");
      $("#bind-repo-input").focus();
    }

    function closeBindModal() {
      $("#bind-modal-backdrop").classList.add("hidden");
      state.bindTargetDir = "";
    }

    $("#bind-modal-cancel").addEventListener("click", closeBindModal);
    $("#bind-modal-save").addEventListener("click", async () => {
      const dirName = state.bindTargetDir;
      const repoUrl = $("#bind-repo-input").value.trim();
      const branch = $("#bind-branch-input").value.trim();
      const relPath = $("#bind-relpath-input").value.trim();
      const markLatest = $("#bind-mark-latest").checked;
      if (!repoUrl) {
        toast("请输入 GitHub 仓库地址。", "warn");
        return;
      }
      const res = await api().bind_installed_plugin(dirName, repoUrl, branch, relPath, markLatest);
      if (handleTaskStart(res)) {
        closeBindModal();
      }
    });
    $("#bind-modal-unbind").addEventListener("click", async () => {
      const dirName = state.bindTargetDir;
      const res = await api().unbind_plugin(dirName);
      if (res.ok) {
        toast("已解除 GitHub 绑定（本地插件未受影响）。", "info");
        closeBindModal();
        await refreshOverview(false);
      } else {
        toast(res.error || "解绑失败", "error");
      }
    });

    // Dashboard buttons
    $("#dash-check-updates").addEventListener("click", async () => handleTaskStart(await api().check_updates(null)));
    $("#dash-quick-repair").addEventListener("click", () => switchTab("repair"));
    $("#btn-launch-agy").addEventListener("click", async () => {
      const res = await api().quick_launch_antigravity();
      if (res.ok) toast("已发送启动 Antigravity 指令。", "success");
      else toast(res.error || "启动失败", "error");
    });
    $("#btn-probe-proxy").addEventListener("click", async () => {
      toast("正在探测本地 SOCKS5 代理端口...", "info");
      const r = await api().probe_proxy();
      if (r.port) toast(`探测成功：127.0.0.1:${r.port}`, "success");
      else toast("未探测到可用 SOCKS5 代理端口。", "warn");
      await refreshOverview(false);
    });

    // Plugin Center
    $("#btn-check-all-updates").addEventListener("click", async () => handleTaskStart(await api().check_updates(null)));
    $("#chk-select-all-builtin").addEventListener("change", (e) => {
      $$("#builtin-plugin-list .chk-plugin-item").forEach((c) => (c.checked = e.target.checked));
    });
    $("#chk-select-all-custom").addEventListener("change", (e) => {
      $$("#custom-plugin-list .chk-plugin-item").forEach((c) => (c.checked = e.target.checked));
    });
    $("#btn-install-selected").addEventListener("click", async () => {
      const ids = $$(".chk-plugin-item:checked").map((el) => el.value);
      if (!ids.length) {
        toast("当前没有勾选需要更新的组件（可先点击“检查全部更新”，或手动勾选）。", "info");
        return;
      }
      handleTaskStart(await api().install_selected_plugins(ids, false));
    });
    $("#btn-inspect-github").addEventListener("click", async () => {
      const url = $("#github-url-input").value.trim();
      handleTaskStart(await api().inspect_github(url));
    });
    $("#github-url-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") $("#btn-inspect-github").click();
    });
    $("#btn-open-scripts-dir").addEventListener("click", () => {
      if (state.overview) api().open_path(state.overview.paths.scripts_dir);
    });

    // External JSON Feeds
    $("#btn-import-feed-url").addEventListener("click", async () => {
      const url = $("#feed-url-input").value.trim();
      if (handleTaskStart(await api().import_feed_url(url))) {
        $("#feed-url-input").value = "";
      }
    });
    $("#feed-url-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") $("#btn-import-feed-url").click();
    });
    $("#btn-import-feed-local").addEventListener("click", async () => {
      const res = await api().import_feed_local();
      if (res.ok) {
        toast(`已导入外部清单：${res.data.name}`, "success");
        await refreshOverview(false);
      } else if (!res.cancelled) {
        toast(res.error || "导入失败", "error");
      }
    });

    // Installed tab
    $("#btn-open-plugins-dir").addEventListener("click", () => {
      if (state.overview) api().open_path(state.overview.paths.plugins_dir);
    });
    $("#btn-rescan-installed").addEventListener("click", () => refreshOverview(false));

    // Delegated clicks for dynamic buttons
    document.body.addEventListener("click", async (e) => {
      const target = e.target.closest("button");
      if (!target) return;

      if (target.classList.contains("btn-install-one")) {
        const force = target.dataset.force === "1";
        handleTaskStart(await api().install_selected_plugins([target.dataset.id], force));
      } else if (target.classList.contains("btn-install-feed-item")) {
        handleTaskStart(await api().install_from_feed(target.dataset.feed, target.dataset.entry));
      } else if (target.classList.contains("btn-inspect-shortcut")) {
        $("#github-url-input").value = target.dataset.url;
        handleTaskStart(await api().inspect_github(target.dataset.url));
      } else if (target.classList.contains("btn-refresh-feed")) {
        handleTaskStart(await api().refresh_feed(target.dataset.feed));
      } else if (target.classList.contains("btn-delete-feed")) {
        const ok = await confirmModal("移除外部清单", `确定移除订阅清单 “${target.dataset.name}” 吗？\n\n这不会卸载你已经安装好的插件。`);
        if (ok) {
          await api().delete_feed(target.dataset.feed);
          toast("已移除清单。", "info");
          await refreshOverview(false);
        }
      } else if (target.classList.contains("btn-bind-github")) {
        openBindModal(target.dataset.dir);
      } else if (target.classList.contains("btn-unbind-github")) {
        const ok = await confirmModal("解除 GitHub 绑定", `确定取消 “${target.dataset.name}” 的 GitHub 仓库绑定吗？\n\n这只会停止追踪更新，不会删除已安装的本地插件。`);
        if (ok) {
          const res = await api().unbind_plugin(target.dataset.dir);
          if (res.ok) {
            toast("已解除绑定。", "info");
            await refreshOverview(false);
          } else {
            toast(res.error || "解绑失败", "error");
          }
        }
      } else if (target.classList.contains("btn-uninstall")) {
        const ok = await confirmModal(
          "确认卸载插件",
          `确定要卸载 “${target.dataset.name}” 吗？\n\n这只会移除对应外部插件目录，不会修改 Antigravity 内置插件或 config.json。`
        );
        if (ok) {
          handleTaskStart(await api().uninstall_plugin(target.dataset.id));
        }
      } else if (target.classList.contains("btn-open-path")) {
        await api().open_path(target.dataset.path);
      } else if (target.classList.contains("btn-run-script")) {
        const ok = await confirmModal(
          "运行外部脚本",
          `即将在新终端窗口运行脚本：\n${target.dataset.script}\n\n请确认你信任该 GitHub 仓库代码。`
        );
        if (ok) {
          const res = await api().run_downloaded_script(target.dataset.dir, target.dataset.script);
          if (!res.ok) toast(res.error || "启动脚本失败", "error");
        }
      } else if (target.classList.contains("btn-apply-preset")) {
        const replace = $("#chk-rule-replace").checked;
        handleTaskStart(
          await api().apply_rule_action("Install", state.ruleScope, state.ruleProjectPath, target.dataset.id, replace, false)
        );
      } else if (target.classList.contains("btn-delete-preset")) {
        const ok = await confirmModal("移除规则预设", `确定从本地预设列表移除 “${target.dataset.name}” 吗？\n\n这不会删除当前正在生效的 GEMINI.md。`);
        if (ok) {
          const res = await api().remove_rule_preset(target.dataset.id);
          if (res.ok) {
            toast(res.message || "已移除", "info");
            loadRules();
          } else {
            toast(res.error || "移除失败", "error");
          }
        }
      } else if (target.classList.contains("pick-path-btn")) {
        const picked = await api().pick_folder("选择目录");
        if (picked.ok && picked.path) {
          $(`#${target.dataset.target}`).value = picked.path;
        }
      }
    });

    // Rules tab
    $$(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.ruleScope = btn.dataset.scope;
        $("#project-path-bar").classList.toggle("hidden", state.ruleScope !== "Project");
        if (state.ruleScope === "Global" || state.ruleProjectPath) {
          loadRules();
        }
      });
    });
    $("#btn-pick-project").addEventListener("click", async () => {
      const picked = await api().pick_folder("选择项目根目录");
      if (picked.ok && picked.path) {
        state.ruleProjectPath = picked.path;
        $("#rule-project-path").value = picked.path;
        loadRules();
      }
    });
    $("#btn-load-project-rule").addEventListener("click", () => {
      state.ruleProjectPath = $("#rule-project-path").value.trim();
      loadRules();
    });
    $("#btn-refresh-rules").addEventListener("click", loadRules);
    $("#btn-import-local-rule").addEventListener("click", async () => {
      const res = await api().import_local_rule();
      if (res.ok) {
        toast("已导入本地规则预设。", "success");
        loadRules();
      } else if (!res.cancelled) {
        toast(res.error || "导入失败", "error");
      }
    });
    $("#btn-rule-default").addEventListener("click", async () => {
      handleTaskStart(await api().apply_rule_action("Default", state.ruleScope, state.ruleProjectPath, "", false, false));
    });
    $("#btn-rule-restore-last").addEventListener("click", async () => {
      const replace = $("#chk-rule-replace").checked;
      handleTaskStart(await api().apply_rule_action("Restore", state.ruleScope, state.ruleProjectPath, "", replace, false));
    });
    $("#btn-rule-restore-orig").addEventListener("click", async () => {
      const replace = $("#chk-rule-replace").checked;
      handleTaskStart(await api().apply_rule_action("Restore", state.ruleScope, state.ruleProjectPath, "", replace, true));
    });

    // Repair tab
    function selectedRepairComponents() {
      return $$(".repair-comp:checked").map((c) => c.value);
    }
    $("#btn-repair-check").addEventListener("click", async () => {
      handleTaskStart(
        await api().run_repair(selectedRepairComponents(), false, true, $("#chk-repair-cdp").checked)
      );
    });
    $("#btn-repair-run").addEventListener("click", async () => {
      const comps = selectedRepairComponents();
      const updateFirst = $("#chk-repair-update-first").checked;
      const ok = await confirmModal(
        "确认修复并重启 Antigravity",
        `将部署以下组件：${comps.join("、")}\n\n操作将先关闭当前运行的 Antigravity 客户端，完成备份与校验部署后自动重启。请确认已保存工作。`
      );
      if (ok) {
        handleTaskStart(
          await api().run_repair(comps, updateFirst, false, $("#chk-repair-cdp").checked)
        );
      }
    });
    $("#btn-restore-clean-asar").addEventListener("click", async () => {
      const ok = await confirmModal(
        "还原纯净原版 app.asar",
        "将关闭 Antigravity，用 app.asar.bak 覆盖恢复未汉化的纯净原版客户端并重新启动。确定继续？"
      );
      if (ok) {
        handleTaskStart(await api().restore_original_asar());
      }
    });
    $("#btn-open-backups-dir").addEventListener("click", () => {
      if (state.overview) api().open_path(state.overview.paths.backups_dir);
    });

    // Settings & Logs
    async function saveAllSettings() {
      const updates = {
        proxy_mode: $("#set-proxy-mode").value,
        custom_proxy: $("#set-custom-proxy").value.trim(),
        preferred_socks_port: Number($("#set-preferred-port").value) || 0,
        github_token: $("#set-github-token").value.trim(),
        antigravity_dir: $("#set-agy-dir").value.trim(),
        plugins_dir: $("#set-plugins-dir").value.trim(),
        scratch_dir: $("#set-scratch-dir").value.trim(),
        enable_cdp_args: $("#chk-repair-cdp").checked,
      };
      const res = await api().update_settings(updates);
      if (res.ok) {
        state.settingsDirty = false;
        applySettingsToForm(res.settings, true);
        toast(
          res.settings && res.settings.github_token
            ? "设置与 GitHub Token 已保存。"
            : "设置已保存。",
          "success"
        );
        await refreshOverview(true);
      }
    }

    [
      "#set-proxy-mode",
      "#set-custom-proxy",
      "#set-preferred-port",
      "#set-github-token",
      "#set-agy-dir",
      "#set-plugins-dir",
      "#set-scratch-dir",
    ].forEach((sel) => {
      const el = $(sel);
      if (!el) return;
      const markDirty = () => {
        state.settingsDirty = true;
        updateTokenBadge("", true);
      };
      el.addEventListener("input", markDirty);
      el.addEventListener("change", markDirty);
    });

    $("#set-github-token").addEventListener("keydown", (e) => {
      if (e.key === "Enter") saveAllSettings();
    });
    $("#btn-save-network-settings").addEventListener("click", saveAllSettings);
    $("#btn-save-settings").addEventListener("click", saveAllSettings);
    $("#btn-test-github-token").addEventListener("click", async () => {
      const typed = $("#set-github-token").value.trim();
      toast("正在检测 GitHub Token 与配额...", "info");
      const res = await api().test_github_token(typed);
      if (res.ok) {
        if (res.authenticated) {
          const extra = state.settingsDirty ? "（别忘了点“保存网络与 Token 设置”）" : "";
          toast(`Token 有效${res.login ? `（${res.login}）` : ""}：配额 ${res.remaining}/${res.limit}${extra}`, "success");
        } else {
          toast(`当前匿名模式：REST API 配额 ${res.remaining}/${res.limit}（分支检查已走免配额通道）`, "info");
        }
      } else {
        toast(res.error || "Token 验证失败", "error");
      }
    });
    $("#btn-open-logs-dir").addEventListener("click", () => {
      if (state.overview) api().open_path(state.overview.paths.logs_dir);
    });
    $("#btn-clear-logs").addEventListener("click", async () => {
      await api().clear_logs();
      state.logLines = [];
      $("#drawer-log-view").textContent = "";
      $("#full-log-view").textContent = "";
    });
  }

  let initialized = false;
  async function init() {
    if (initialized) return;
    initialized = true;
    bindEvents();
    await refreshOverview(false);
    await pollTaskState();
    state.pollTimer = setInterval(pollTaskState, 450);
  }

  window.addEventListener("pywebviewready", init);
  if (window.pywebview && window.pywebview.api) {
    init();
  }
})();
