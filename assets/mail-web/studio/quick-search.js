// Nowledge Mem inspired global quick-recall palette (Cmd/Ctrl+K).
export function createQuickSearch({ dom, state, actions, api }) {
  const { $, el, button } = dom;
  const trigger = $("quickSearch");
  const dialog = $("quickSearchDialog");
  if (!trigger || !dialog) return null;

  let built = false;
  let scopeKind = "wiki"; // "wiki" | "discuss" | "goal"
  let results = [];
  let activeIndex = -1;
  let searchSeq = 0;
  let inputEl, submitBtn, goalLabel, goalToggle, statusEl, listEl, scopeBtns = [];

  function build() {
    if (built) return;
    built = true;

    const header = el("header", "quick-search-header");
    const closeBtn = button("×", () => close(), "quick-search-close");
    closeBtn.setAttribute("aria-label", "关闭全局检索");
    header.append(el("span", null, "全局检索 · Recall"), closeBtn);

    const scopeBar = el("div", "quick-search-scopes");
    scopeBtns = [];
    for (const [key, label] of [
      ["wiki", "Wiki 知识"],
      ["discuss", "讨论"],
      ["goal", "目标"],
    ]) {
      const b = button(
        label,
        () => {
          if (scopeKind === key) return;
          scopeKind = key;
          syncScopeUi();
          if ((inputEl?.value || "").trim()) void runSearch();
          else {
            results = [];
            activeIndex = -1;
            listEl.replaceChildren();
            statusEl.textContent = "";
          }
        },
        key === scopeKind ? "records-filter-pill active" : "records-filter-pill",
      );
      b.dataset.scope = key;
      b.setAttribute("aria-pressed", key === scopeKind ? "true" : "false");
      scopeBtns.push(b);
      scopeBar.append(b);
    }

    const form = el("form", "quick-search-form");
    inputEl = el("input");
    inputEl.type = "search";
    inputEl.placeholder = "输入关键词或问题…（Enter 检索 · ↑↓ 选择 · Esc 关闭）";
    inputEl.setAttribute("aria-label", "全局知识检索关键词");
    submitBtn = el("button", "soft", "检索");
    submitBtn.type = "submit";
    form.append(inputEl, submitBtn);

    const optionsBar = el("div", "quick-search-options");
    goalLabel = el("label", "quick-search-goal");
    goalToggle = el("input");
    goalToggle.type = "checkbox";
    goalLabel.append(goalToggle, el("span", null, "关联当前目标 (goal boost)"));
    statusEl = el("span", "quick-search-status");
    statusEl.setAttribute("role", "status");
    optionsBar.append(goalLabel, statusEl);

    listEl = el("div", "quick-search-results");
    listEl.setAttribute("role", "listbox");

    form.onsubmit = (event) => {
      event.preventDefault();
      void runSearch();
    };
    inputEl.onkeydown = (event) => {
      if (event.key === "ArrowDown") {
        if (!results.length) return;
        event.preventDefault();
        setActive((activeIndex + 1) % results.length);
      } else if (event.key === "ArrowUp") {
        if (!results.length) return;
        event.preventDefault();
        setActive((activeIndex - 1 + results.length) % results.length);
      } else if (event.key === "Enter" && activeIndex >= 0 && results[activeIndex]) {
        event.preventDefault();
        void openHit(results[activeIndex]);
      }
    };

    dialog.oncancel = (event) => {
      event.preventDefault();
      close();
    };

    dialog.replaceChildren(header, scopeBar, form, optionsBar, listEl);
    syncScopeUi();
  }

  function syncScopeUi() {
    for (const b of scopeBtns) {
      const active = b.dataset.scope === scopeKind;
      b.className = active ? "records-filter-pill active" : "records-filter-pill";
      b.setAttribute("aria-pressed", active ? "true" : "false");
    }
    if (goalLabel) goalLabel.hidden = scopeKind !== "wiki";
  }

  function setActive(index) {
    activeIndex = index;
    const rows = listEl ? [...listEl.children] : [];
    rows.forEach((row, idx) => {
      const selected = idx === activeIndex;
      row.setAttribute("aria-selected", selected ? "true" : "false");
      if (selected && typeof row.scrollIntoView === "function") {
        row.scrollIntoView({ block: "nearest" });
      }
    });
  }

  async function openHit(hit) {
    if (!actions.canLeave()) return;
    if (hit._bucket === "discuss" || hit._bucket === "goal") {
      const targetTab = hit._bucket === "discuss" ? "discuss" : "goals";
      close();
      if (typeof actions.openDatedRecordFromSearch === "function") {
        await actions.openDatedRecordFromSearch(targetTab, hit.date, hit.path);
      } else if (hit.date && typeof actions.selectDatedRecord === "function") {
        await actions.selectDatedRecord(hit.date, hit.path);
      } else {
        await actions.inspect?.(hit.path);
      }
      return;
    }
    const targetPath = hit.file_path || hit.path || hit.uri || hit.slug || "";
    close();
    if (typeof actions.openKnowledgeNode === "function") {
      await actions.openKnowledgeNode(targetPath);
    } else {
      state.pendingNodePath = targetPath;
      state.learn = "graph";
      await actions.navigate("learning");
    }
  }

  function renderResults(result, elapsedMs) {
    listEl.replaceChildren();
    const diag = result.diagnostics || {};
    const backend = diag.actual_backends?.join(", ") || "recall";
    const knowledgeHits = [...(result.knowledge || []), ...(result.team_knowledge || [])];
    results = knowledgeHits;
    activeIndex = results.length ? 0 : -1;

    if (diag.abstained) {
      const topScore = diag.score_summary?.top_score;
      const minScore = diag.min_score;
      statusEl.textContent = `${backend} · ${elapsedMs} ms · 已拒答`;
      const banner = el("div", "query-abstention");
      banner.append(
        el("strong", null, `已拒答：全部候选低于阈值 min_score=${minScore}`),
        el(
          "span",
          null,
          topScore !== undefined
            ? `最高候选分 ${Number(topScore).toFixed(2)}；可在「学习 → 参数」校准 recall_min_score。`
            : "当前问题与知识库相关性不足。",
        ),
      );
      listEl.append(banner);
      return;
    }

    statusEl.textContent = `${backend} · ${elapsedMs} ms · ${results.length} 命中`;
    if (!results.length) {
      listEl.append(el("div", "empty", "没有匹配的 Wiki 页面"));
      return;
    }

    results.forEach((hit, idx) => {
      const item = button("", () => void openHit(hit), "quick-search-item");
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", idx === 0 ? "true" : "false");

      const top = el("div", "quick-search-item-head");
      const title = el("strong", null, hit.title || hit.slug || "未命名");
      const scoreVal = hit.relevance ?? hit.score;
      const metaText = [
        hit.domain || hit.type || "",
        Number.isFinite(scoreVal) ? `score ${Number(scoreVal).toFixed(2)}` : "",
      ]
        .filter(Boolean)
        .join(" · ");
      top.append(title, el("span", "quick-search-score", metaText));
      item.append(top);

      if (hit.body_preview) {
        item.append(el("p", "hit-snippet", hit.body_preview));
      }
      if (Array.isArray(hit.reasons) && hit.reasons.length) {
        item.append(el("small", "hit-reasons", hit.reasons.slice(0, 3).join(" · ")));
      } else if (hit.score_components) {
        const sc = hit.score_components;
        const nodeLabel = typeof sc.node === "string"
          ? sc.node
          : sc.node?.heading || sc.node?.title || (Number.isInteger(sc.node?.index) ? `节点 #${sc.node.index + 1}` : "");
        const chips = [
          nodeLabel ? `命中：${nodeLabel}` : "",
          sc.injection_boost > 1 ? `加权 ×${sc.injection_boost}` : "",
        ].filter(Boolean);
        if (chips.length) item.append(el("small", "hit-reasons", chips.join(" · ")));
      }
      listEl.append(item);
    });
  }

  function renderScopeResults(kind, items, elapsedMs) {
    listEl.replaceChildren();
    results = items;
    activeIndex = results.length ? 0 : -1;
    const label = kind === "discuss" ? "讨论" : "目标";
    statusEl.textContent = `${label} · ${elapsedMs} ms · ${results.length} 命中`;
    if (!results.length) {
      listEl.append(el("div", "empty", `没有匹配的${label}记录`));
      return;
    }
    results.forEach((hit, idx) => {
      const item = button("", () => void openHit(hit), "quick-search-item");
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", idx === 0 ? "true" : "false");
      const top = el("div", "quick-search-item-head");
      top.append(
        el("strong", null, hit.title || hit.path),
        el("span", "quick-search-score", [hit.date || "长期", hit.status || ""].filter(Boolean).join(" · ")),
      );
      item.append(top);
      if (hit.preview) item.append(el("p", "hit-snippet", hit.preview));
      listEl.append(item);
    });
  }

  async function runSearch() {
    const query = (inputEl?.value || "").trim();
    if (!query) return;
    const seq = ++searchSeq;
    const started = performance.now();
    submitBtn.disabled = true;
    statusEl.textContent = "检索中…";
    try {
      if (scopeKind === "discuss" || scopeKind === "goal") {
        const data = await api.request("/api/studio/scopes?" + new URLSearchParams({ kind: scopeKind }));
        if (seq !== searchSeq) return;
        const q = query.toLocaleLowerCase();
        const seen = new Set();
        const matched = [];
        for (const sc of data?.scopes || []) {
          for (const f of sc.files || []) {
            if (!f?.path || seen.has(f.path)) continue;
            seen.add(f.path);
            if ([f.title, f.preview, f.date, f.path].some((v) => String(v || "").toLocaleLowerCase().includes(q))) {
              matched.push({ ...f, _bucket: scopeKind });
            }
          }
        }
        matched.sort((a, b) => (b.date || "0000-00-00").localeCompare(a.date || "0000-00-00"));
        renderScopeResults(scopeKind, matched.slice(0, 15), Math.round(performance.now() - started));
        return;
      }
      const payload = {
        query,
        limit: 8,
        goal: goalToggle?.checked ? "active" : "none",
      };
      const result = await api.request("/api/workspace/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (seq !== searchSeq) return;
      renderResults(result, Math.round(performance.now() - started));
    } catch (error) {
      if (seq !== searchSeq) return;
      results = [];
      activeIndex = -1;
      statusEl.textContent = "检索失败：" + error.message;
      listEl.replaceChildren();
    } finally {
      if (seq === searchSeq) submitBtn.disabled = false;
    }
  }

  function open(initialQuery = "") {
    build();
    if (initialQuery) inputEl.value = initialQuery;
    if (typeof dialog.showModal === "function" && !dialog.open) dialog.showModal();
    else dialog.open = true;
    if (typeof inputEl.focus === "function") inputEl.focus();
  }

  function close() {
    searchSeq++;
    if (typeof dialog.close === "function" && dialog.open) dialog.close();
    else dialog.open = false;
  }

  trigger.onclick = () => open();
  const onKeyDown = (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key?.toLowerCase() === "k") {
      event.preventDefault();
      if (dialog.open) close();
      else open();
    }
  };
  document.addEventListener("keydown", onKeyDown);

  return {
    open,
    close,
    destroy() {
      document.removeEventListener("keydown", onKeyDown);
    },
  };
}
