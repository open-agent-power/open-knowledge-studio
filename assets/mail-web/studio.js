import { createLibrariesView } from "./studio/libraries.js";
import { renderOnboarding } from "./studio/onboarding.js";
import { createStudioState, shiftDate } from "./studio/state.js";
import { $, el, button } from "./studio/dom.js";
import { createStudioApi } from "./studio/api.js";
import { createDiscussionView } from "./studio/discussion.js";
import { createGoalsView } from "./studio/goals.js";
import { createLearningView } from "./studio/learning.js";
import { createSettingsView } from "./studio/settings.js";
import { createQuickSearch } from "./studio/quick-search.js";
import { createDatePicker } from "./studio/date-picker.js";
/* The Studio owns navigation and file selection. Existing feature pages own
   knowledge reading, review, execution records, versions and telemetry. */
(() => {
  const M = window.OksStudioModel;
  const state = createStudioState();
  const status = (text) => ($("status").textContent = text || "");
  const writable = () => state.context?.local_edit === true;
  const canLeave = () => {
    if (state.saving) {
      status("保存中…");
      return false;
    }
    if (state.commentDraft) {
      status("请先发送或放弃未发送留言");
      return false;
    }
    if (state.dirty || state.settingsDirty) {
      status("请先保存或取消修改");
      return false;
    }
    return true;
  };
  const api = createStudioApi(window.OksWorkspace, () => state.context);
  const { request, post } = api;
  const dom = { $, el, button };
  const actions = {
    canLeave,
    render,
    saveDocument,
    loadView,
    status,
    writable,
    scopeFile,
    inspect,
    navigate,
    openKnowledgeNode,
    changeDate,
    selectDatedRecord,
    openDatedRecordFromSearch,
    updateRoute,
    setDiscussionMode,
  };
  const librariesView = createLibrariesView({ dom, actions, api });
  const quickSearchView = typeof createQuickSearch === "function"
    ? createQuickSearch({ dom, state, actions, api })
    : null;
  const datePickerView = typeof createDatePicker === "function"
    ? createDatePicker({ dom, state, actions, api })
    : null;
  $("instance").onclick = () => librariesView.open();
  const settingsView = createSettingsView({
    dom,
    state,
    actions,
    api,
  });
  const discussionView = createDiscussionView({
    dom,
    state,
    actions,
    model: M,
    api,
  });
  const goalsView = createGoalsView({
    dom,
    state,
    actions,
    model: M,
    api,
  });
  const learningView = createLearningView({
    dom,
    state,
    actions,
    api,
    settingsView,
  });
  const renderDiscussion = () => discussionView.render();
  const renderGoals = () => goalsView.render();
  const renderLearning = () => learningView.render();
  function localDate() {
    const n = new Date();
    return [
      n.getFullYear(),
      String(n.getMonth() + 1).padStart(2, "0"),
      String(n.getDate()).padStart(2, "0"),
    ].join("-");
  }
  function updateRoute() {
    const p = new URLSearchParams({ tab: state.tab });
    if (state.date && state.tab !== "learning") p.set("date", state.date);
    if (state.selected && state.tab === "goals") p.set("file", state.selected);
    if (state.tab === "discuss") {
      if (state.discuss === "history") p.set("view", "history");
      else p.set("view", "graph"); // Preserve explicitly opened legacy Draft links.
      if (state.discuss === "graph" && state.scope) p.set("scope", state.scope);
    }
    if (state.tab === "learning") p.set("view", state.learn);
    history.replaceState(null, "", "#" + p);
  }
  function restore() {
    state.legacyPanelHash = null;
    const raw = location.hash.slice(1),
      params = new URLSearchParams(raw),
      name = raw.split("&")[0];
    if (
      !params.has("tab") &&
      (name.startsWith("wiki") ||
        ["collaboration", "messages", "agents"].includes(name) ||
        params.has("view"))
    ) {
      state.legacyPanelHash = raw;
      state.tab = "learning";
      // Legacy reader scope is a knowledge domain/tag, not a Goal path.
      state.scope = "";
      state.learn =
        name === "agents"
          ? "members"
          : ["collaboration", "messages"].includes(name)
            ? "mail"
            : "graph";
      return;
    }
    state.tab =
      params.get("tab") ||
      {
        wiki: "learning",
        "wiki-overview": "learning",
        messages: "learning",
        agents: "learning",
        goals: "goals",
      }[raw] ||
      "discuss";
    if (!["discuss", "goals", "learning"].includes(state.tab))
      state.tab = "discuss";
    state.scope = params.get("scope") || "";
    state.discuss = state.tab === "discuss" && (params.get("view") === "graph" ||
      (!params.has("view") && state.scope.startsWith("drafts/")))
      ? "graph" : "history";
    state.date =
      params.get("date") ||
      state.scope
        .match(/(\d{4})\/(\d{2})\/(\d{2})/)
        ?.slice(1)
        .join("-") ||
      state.date;
    state.selected = params.get("file") || "";
    if (state.tab === "learning")
      state.learn = params.get("view") ||
        { messages: "mail", agents: "members" }[raw] || "graph";
  }
  async function selectDate() {
    if (state.tab === "discuss" && state.discuss === "graph") {
      if (!state.date) state.date = localDate();
      if (state.scope && !state.scope.startsWith("drafts/") && !state.scope.startsWith("raw/"))
        state.scope = "";
      return;
    }
    if (state.tab === "learning") {
      $("scope").value = state.date || (state.date = localDate());
      state.scope = "";
      return;
    }
    const kind = state.tab === "discuss" ? "discuss" : "goal";
    if (!state.date) state.date = localDate();
    $("scope").value = state.date;
    state.scope =
      (kind === "discuss" ? "profiles/discuss/" : "profiles/goals/") +
      state.date.replaceAll("-", "/");
  }
  async function loadView(force = false) {
    if (state.viewLoading && !force) return;
    if (!state.scope && !(state.tab === "discuss" && state.discuss === "graph")) {
      state.view = null;
      render();
      return;
    }
    const ticket = ++state.loading,
      at = state.scope,
      tab = state.tab,
      date = state.date,
      discuss = state.discuss,
      context = state.context;
    const current = () => ticket === state.loading && at === state.scope &&
      tab === state.tab && date === state.date && discuss === state.discuss &&
      context === state.context;
    state.viewLoading = true;
    let next;
    try {
      next = await request(
        tab === "discuss" && discuss === "graph" ? "/api/studio/drafts" :
        "/api/studio/view?" +
          new URLSearchParams({
            kind: state.tab === "discuss" ? "discuss" : "goal",
            date: state.date,
          }),
      );
    } finally {
      if (ticket === state.loading) state.viewLoading = false;
    }
    if (!current()) return;
    if (next.knowledge_base !== state.context.knowledge_base) {
      window.OksWorkspace.recovery();
      status("知识库已切换，请重新连接");
      return;
    }
    if ($("connectionRecovery")) $("connectionRecovery").hidden = true;
    if (state.dirty || state.saving) {
      if (state.view && next.version !== state.view.version)
        status("文件已有更新，请先保存或重新读取");
      return;
    }
    if (
      force ||
      !state.view ||
      state.view.version !== next.version ||
      state.view.scope !== next.scope
    ) {
      const updateDiscussion = tab === "discuss" && discuss === "graph" &&
        state.view?.scope === next.scope;
      state.view = next;
      if (
        !state.view.files?.[state.selected] ||
        state.view.files[state.selected].kind !== "goal"
      )
        state.selected = state.view.entry;
      if (updateDiscussion && discussionView.update()) updateRoute();
      else if (state.tab !== "learning") render();
    }
    if (!state.settingsDirty && !state.dirty)
      status(next.warnings?.length ? next.warnings.join("；") : "");
  }
  async function navigate(tab) {
    if (!canLeave()) return;
    state.tab = tab;
    if (tab === "discuss") state.discuss = "history";
    state.scope = "";
    state.selected = "";
    await selectDate();
    if (tab !== "learning") await loadView(true);
    else render();
  }
  async function openKnowledgeNode(targetPath) {
    if (!canLeave()) return;
    if (state.tab === "learning" && state.learn === "graph" && typeof learningView.openNode === "function") {
      state.pendingNodePath = null;
      await learningView.openNode(targetPath);
      return;
    }
    state.pendingNodePath = targetPath;
    state.tab = "learning";
    state.learn = "graph";
    state.scope = "";
    state.selected = "";
    await selectDate();
    render();
  }
  async function setDiscussionMode(mode) {
    if (!canLeave() || state.discuss === mode) return;
    state.discuss = mode;
    state.scope = state.selected = "";
    state.view = null;
    await selectDate();
    await loadView(true);
  }
  function render() {
    discussionView.destroy();
    goalsView.destroy();
    learningView.destroy();
    document.querySelectorAll("[data-tab]").forEach((b) => {
      if (b.dataset.tab === state.tab) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
    $("scopeBar").hidden = false;
    const dated = state.tab === "goals" ||
      (state.tab === "discuss" && state.discuss === "history");
    $("scope").hidden = !dated;
    document.querySelector('label[for="scope"]').hidden = !dated;
    $("scope").setAttribute("aria-label", "日期");
    $("newGoal").setAttribute(
      "aria-label",
      state.tab === "discuss" ? "新增讨论 Markdown" : "新增目标 Markdown",
    );
    $("newGoal").hidden = state.tab === "learning";
    $("newGoal").disabled = !writable();
    $("newGoal").textContent = state.tab === "goals" ? "新增目标" : "新增讨论";
    $("newGoal").title = writable()
      ? (state.tab === "goals" ? "新增目标" : "当天新增讨论文件（同一天可有多个主题）")
      : "当前只读，请使用启用本地编辑的连接";
    $("previousDay").hidden = $("nextDay").hidden = state.tab === "learning";
    if ($("openDatePicker")) $("openDatePicker").hidden = !dated;
    document.title =
      "OKS · " +
      { discuss: "讨论", goals: "目标", learning: "学习" }[state.tab];
    if (!writable()) $("newGoal").title = "当前只读，请使用启用本地编辑的连接";
    if (state.tab === "discuss") {
      $("previousDay").hidden = $("nextDay").hidden = state.discuss !== "history";
      if ($("openDatePicker")) $("openDatePicker").hidden = state.discuss !== "history";
    }
    $("content").replaceChildren();
    renderOnboarding({ dom, state, actions, api });
    updateRoute();
    if (state.tab === "learning") {
      renderLearning();
      return;
    }
    if (!state.view || (state.tab === "discuss" && state.discuss === "history" && !state.view.entries?.length)) {
      $("content").append(
        el("div", "empty", state.tab === "discuss" ? "当前日期暂无讨论" : "当前日期暂无目标"),
      );
      if (state.tab === "discuss" && state.discuss === "history")
        void datePickerView?.renderEmptyDayOverview($("content"), "discuss");
      return;
    }
    if (state.tab === "discuss") renderDiscussion();
    else {
      renderGoals();
      if (state.tab === "goals" && !state.view?.entries?.length)
        void datePickerView?.renderEmptyDayOverview($("content"), "goal");
    }
  }
  function scopeFile(path) {
    if (state.view?.files[path]?.kind === "goal") {
      if (!canLeave()) return;
      state.selected = path;
      state.mode = "list";
      state.tab = "goals";
      render();
    } else void inspect(path);
  }
  async function inspect(path) {
    try {
      let item = state.view?.files?.[path];
      if (!item || typeof item.body_html !== "string") {
        item = await request("/api/studio/file?" + new URLSearchParams({ path }));
      }
      const title = item.title || path;
      const canEditDiscuss =
        writable() &&
        typeof path === "string" &&
        (path.startsWith("profiles/discuss/") || path.startsWith("discuss/"));
      $("fileTitle").textContent = title;
      if ($("filePath")) $("filePath").textContent = item.path || path;
      $("fileText").textContent = item.text || "";
      const bodyEl = $("fileBody");
      const toggleBtn = $("toggleFileMode");
      const editBtn = $("editFileMode");
      const editorEl = $("fileEditor");
      const editFooter = $("fileEditFooter");
      const editError = $("fileEditError");
      const saveBtn = $("saveFileEdit");
      const cancelBtn = $("cancelFileEdit");

      let mode = bodyEl && typeof item.body_html === "string" ? "read" : "raw";

      const renderBodyHtml = (doc) => {
        if (!bodyEl || typeof doc.body_html !== "string") return;
        bodyEl.innerHTML = doc.body_html;
        const first = bodyEl.firstElementChild;
        if (first && /^H[1-6]$/.test(first.tagName) && first.textContent.trim() === (doc.title || title).trim()) {
          first.remove();
        }
      };
      renderBodyHtml(item);

      const syncMode = () => {
        const editing = mode === "edit";
        if (bodyEl) bodyEl.hidden = mode !== "read";
        $("fileText").hidden = mode !== "raw";
        if (editorEl) editorEl.hidden = !editing;
        if (editFooter) editFooter.hidden = !editing;
        if (editError) {
          editError.hidden = true;
          editError.textContent = "";
        }
        if (toggleBtn) {
          toggleBtn.hidden = editing || !(bodyEl && typeof item.body_html === "string");
          toggleBtn.textContent = mode === "raw" ? "阅读" : "源码";
        }
        if (editBtn) {
          editBtn.hidden = !canEditDiscuss || editing;
        }
      };

      if (toggleBtn) {
        toggleBtn.onclick = () => {
          mode = mode === "raw" ? "read" : "raw";
          syncMode();
        };
      }
      if (editBtn && editorEl && editFooter && saveBtn && cancelBtn) {
        editBtn.onclick = () => {
          editorEl.value = item.text || "";
          mode = "edit";
          syncMode();
          editorEl.focus?.();
        };
        editorEl.oninput = () => {
          state.dirty = editorEl.value !== (item.text || "");
        };
        cancelBtn.onclick = () => {
          if (state.saving) return;
          state.dirty = false;
          mode = bodyEl && typeof item.body_html === "string" ? "read" : "raw";
          syncMode();
        };
        saveBtn.onclick = async () => {
          if (state.saving) return;
          saveBtn.disabled = true;
          cancelBtn.disabled = true;
          const ok = await saveDocument(item, editorEl.value);
          saveBtn.disabled = false;
          cancelBtn.disabled = false;
          if (!ok) {
            if (editError) {
              editError.textContent = $("status").textContent || "保存失败";
              editError.hidden = false;
            }
            return;
          }
          const fresh = await request("/api/studio/file?" + new URLSearchParams({ path: item.path || path }));
          item = fresh;
          $("fileTitle").textContent = fresh.title || title;
          $("fileText").textContent = fresh.text || "";
          renderBodyHtml(fresh);
          mode = bodyEl && typeof fresh.body_html === "string" ? "read" : "raw";
          syncMode();
        };
      }
      $("closeFile").onclick = () => {
        if (mode === "edit" && !canLeave()) return;
        $("fileDialog").close();
      };
      syncMode();
      $("fileDialog").showModal();
    } catch (e) {
      status(e.message);
    }
  }
  async function saveDocument(file, text) {
    if (state.saving) return false;
    status("保存中…");
    state.saving = true;
    let committed = false;
    try {
      const saved = await post("/api/studio/file", {
        path: file.path,
        text,
        expected_sha256: file.sha256,
        actor: "studio-user",
      });
      committed = true;
      state.dirty = false;
      state.saving = false;
      if (saved?.path === file.path && state.view?.files)
        state.view.files[file.path] = saved;
      await loadView(true);
      status("");
      return true;
    } catch (e) {
      state.saving = false;
      state.dirty = !committed;
      status(committed ? "已保存，刷新失败：" + e.message : e.message);
      return committed;
    }
  }
  function openNew() {
    if (!writable()) return;
    const now = new Date(),
      bucket = state.tab === "discuss" ? "discuss" : "goals";
    const date = state.date.replaceAll("-", "/");
    const title = bucket === "discuss" ? "新讨论" : "新目标";
    $("newPath").value = title;
    $("newText").value =
      bucket === "discuss"
        ? `# ${title}\n\n## 人的判断\n\n## AI 理解\n\n## 待确认\n`
        : `---\ntype: goal\nstatus: active\n---\n\n# ${title}\n\n## [ ] 下一步\n`;
    $("newError").textContent = "";
    $("newDialog").showModal();
  }
  $("newGoal").onclick = () => {
    if (!canLeave()) return;
    if (state.tab === "goals") goalsView.startCreate();
    else openNew();
  };
  const closeNew = () => { if (!state.saving) $("newDialog").close(); };
  $("closeNew").onclick = closeNew;
  $("cancelNew").onclick = closeNew;
  $("newDialog").oncancel = (event) => { if (state.saving) event.preventDefault(); };
  $("closeFile").onclick = () => $("fileDialog").close();
  $("newForm").onsubmit = async (event) => {
    event.preventDefault();
    if (state.saving || !writable()) return;
    const title = $("newPath").value.trim();
    if (!title || /[/\\\r\n]/.test(title)) {
      $("newError").textContent = "标题不能含路径分隔符";
      return;
    }
    const path = `profiles/${state.tab === "discuss" ? "discuss" : "goals"}/${state.date.replaceAll("-", "/")}/${title}.md`;
    state.saving = true;
    $("createNew").disabled = true;
    $("cancelNew").disabled = true;
    $("closeNew").disabled = true;
    let committed = false;
    try {
      await post("/api/studio/file", {
        path,
        text: $("newText").value,
        create: true,
        expected_sha256: null,
      });
      committed = true;
      $("newDialog").close();
      state.selected = path;
      state.scope = path;
      state.tab = path.startsWith("profiles/discuss/") ? "discuss" : "goals";
      if (state.tab === "discuss") state.discuss = "history";
      await selectDate();
      state.saving = false;
      await loadView(true);
    } catch (e) {
      if (committed) status("已保存，刷新失败：" + e.message);
      else $("newError").textContent = e.message;
    } finally {
      state.saving = false;
      $("createNew").disabled = false;
      $("cancelNew").disabled = false;
      $("closeNew").disabled = false;
    }
  };
  document.querySelectorAll("[data-tab]").forEach(
    (b) =>
      (b.onclick = () => {
        void navigate(b.dataset.tab).catch((e) => status(e.message));
      }),
  );
  async function changeDate(date) {
    if (!canLeave()) { $("scope").value = state.date; return; }
    if (!date) { $("scope").value = state.date; return; }
    state.date = date;
    await selectDate();
    state.selected = "";
    state.view = null;
    try {
      if (state.tab === "learning") render();
      else await loadView(true);
    } catch (e) { status(e.message); render(); }
  }
  async function selectDatedRecord(date, filePath) {
    if (!canLeave()) return;
    state.date = date;
    await selectDate();
    state.selected = filePath || "";
    if (state.tab === "goals") state.mode = "list";
    state.view = null;
    try {
      await loadView(true);
      if (filePath && state.tab === "discuss" && !state.view?.files?.[filePath]?.kind?.includes?.("goal")) {
        await inspect(filePath);
      }
    } catch (e) { status(e.message); render(); }
  }
  async function openDatedRecordFromSearch(targetTab, date, filePath) {
    if (!canLeave()) return;
    state.tab = targetTab === "discuss" ? "discuss" : "goals";
    if (state.tab === "discuss") state.discuss = "history";
    if (date) {
      await selectDatedRecord(date, filePath);
      return;
    }
    await selectDate();
    await loadView(true);
    if (filePath) await inspect(filePath);
  }
  $("scope").onchange = event => { void changeDate(event.target.value); };
  for (const [id, step] of [["previousDay", -1], ["nextDay", 1]]) {
    $(id).onclick = () => { void changeDate(shiftDate(state.date || localDate(), step)); };
  }
  window.addEventListener("beforeunload", (event) => {
    if (state.dirty || state.settingsDirty || state.saving) {
      event.preventDefault();
      event.returnValue = "";
    }
    if (state.commentDraft) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  window.addEventListener("hashchange", () => {
    if (!canLeave()) {
      updateRoute();
      return;
    }
    restore();
    void (async () => {
      await selectDate();
      if (state.scope || (state.tab === "discuss" && state.discuss === "graph"))
        await loadView(true);
      else render();
      if (state.tab === "learning") render();
    })().catch((e) => status(e.message));
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.tab !== "learning")
      void loadView().catch((e) => status(e.message));
  });
  document.addEventListener("oks:reconnected", async (event) => {
    state.context = event.detail.context;
    if (event.detail.changedRoot) {
      state.dirty = state.settingsDirty = false;
      state.commentDraft = null;
      state.view = null;
      state.scope = state.selected = "";
      await selectDate();
    }
    await loadView(true);
  });
  restore();
  void (async () => {
    state.context = await window.OksWorkspace.ready;
    if (!state.context) return;
    $("instance").textContent = state.context.knowledge_base
      .split(/[\\/]/)
      .pop();
    $("instance").title = state.context.knowledge_base;
    state.onboarding = await request("/api/studio/onboarding");
    await selectDate();
    if (state.scope || (state.tab === "discuss" && state.discuss === "graph")) await loadView(true);
    else render();
    if (state.tab === "learning") render();
  })().catch((e) => status(e.message));
  let listingTick = 0;
  setInterval(() => {
    if (document.hidden || state.settingsDirty) return;
    void (async () => {
      if (
        !state.dirty &&
        !state.saving &&
        (++listingTick % 5 === 0 || !state.scope)
      )
        await selectDate();
      if (state.scope || (state.tab === "discuss" && state.discuss === "graph")) await loadView();
    })().catch((e) => status(e.message));
  }, 2000);
})();
