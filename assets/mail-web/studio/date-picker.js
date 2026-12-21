// Interactive month calendar + scalable cross-day history browser for 讨论 & 目标.
export function createDatePicker({ dom, state, actions, api }) {
  const { $, el, button } = dom;
  const dialog = $("datePickerDialog");
  const trigger = $("openDatePicker");
  const scopeInput = $("scope");

  const PAGE_SIZE = 20;
  let viewYear = 0;
  let viewMonth = 0; // 1..12
  let queryText = "";
  let activeFilter = "";
  let visibleLimit = PAGE_SIZE;
  let openSeq = 0;
  let overviewSeq = 0;
  let cachedItems = [];
  let cachedMeta = { total_count: 0, truncated: false };

  function currentKind() {
    return state.tab === "discuss" ? "discuss" : "goal";
  }

  function todayIso() {
    const n = new Date();
    return [
      n.getFullYear(),
      String(n.getMonth() + 1).padStart(2, "0"),
      String(n.getDate()).padStart(2, "0"),
    ].join("-");
  }

  function parseYearMonth(dateStr) {
    const m = /^(\d{4})-(\d{2})-\d{2}$/.exec(dateStr || "");
    if (m) return [Number(m[1]), Number(m[2])];
    const now = new Date();
    return [now.getFullYear(), now.getMonth() + 1];
  }

  function cutoffIso(days) {
    const n = new Date();
    n.setDate(n.getDate() - days);
    return [
      n.getFullYear(),
      String(n.getMonth() + 1).padStart(2, "0"),
      String(n.getDate()).padStart(2, "0"),
    ].join("-");
  }

  function normalizeScopes(payload) {
    const seen = new Set();
    const items = [];
    for (const scope of payload?.scopes || []) {
      for (const file of scope.files || []) {
        if (!file?.path || seen.has(file.path)) continue;
        seen.add(file.path);
        items.push({
          path: file.path,
          title: file.title || file.path.split("/").pop()?.replace(/\.md$/i, "") || "未命名",
          date: file.date || null,
          preview: file.preview || "",
          status: String(file.status || "active").toLowerCase(),
        });
      }
    }
    items.sort((a, b) => {
      const da = a.date || "0000-00-00";
      const db = b.date || "0000-00-00";
      if (da !== db) return db.localeCompare(da);
      return a.path.localeCompare(b.path);
    });
    return items;
  }

  function groupByDate(items) {
    const map = new Map();
    for (const item of items) {
      if (!item.date) continue;
      if (!map.has(item.date)) map.set(item.date, []);
      map.get(item.date).push(item);
    }
    return map;
  }

  function isCompletedStatus(status) {
    return ["completed", "done", "archived", "rejected", "superseded", "closed"].includes(
      String(status || "").toLowerCase(),
    );
  }

  function defaultFilterFor(kind, items) {
    if (kind === "goal") {
      return items.some((it) => !isCompletedStatus(it.status)) ? "active" : "all";
    }
    const minDate = cutoffIso(30);
    return items.some((it) => it.date && it.date >= minDate) ? "recent30" : "all";
  }

  function filterOptionsFor(kind) {
    return kind === "goal"
      ? [
          ["active", "进行中"],
          ["completed", "已完成 / 归档"],
          ["all", "全部"],
        ]
      : [
          ["recent30", "近 30 天"],
          ["month", "当月"],
          ["all", "全部"],
        ];
  }

  function applyFilter(kind, items, filterKey) {
    if (filterKey === "all") return items;
    if (kind === "goal") {
      return filterKey === "completed"
        ? items.filter((it) => isCompletedStatus(it.status))
        : items.filter((it) => !isCompletedStatus(it.status));
    }
    if (filterKey === "month") {
      const prefix = `${viewYear}-${String(viewMonth).padStart(2, "0")}`;
      return items.filter((it) => (it.date || "").startsWith(prefix));
    }
    if (filterKey === "recent30") {
      const minDate = cutoffIso(30);
      return items.filter((it) => !it.date || it.date >= minDate);
    }
    return items;
  }

  async function fetchItems(kind) {
    const data = await api.request("/api/studio/scopes?" + new URLSearchParams({ kind }));
    cachedMeta = {
      total_count: data?.total_count ?? 0,
      truncated: Boolean(data?.truncated),
    };
    return normalizeScopes(data);
  }

  async function pickDated(item) {
    if (dialog) close();
    if (!item.date) {
      await actions.inspect?.(item.path);
      return;
    }
    if (typeof actions.selectDatedRecord === "function") {
      await actions.selectDatedRecord(item.date, item.path);
    } else {
      await actions.changeDate?.(item.date);
    }
  }

  function buildRecordCard(kind, item, onPick) {
    const card = button("", () => void onPick(item), "dated-record-card");
    const head = el("div", "dated-record-head");
    head.append(
      el("span", item.date ? "dated-badge" : "dated-badge evergreen", item.date || "长期"),
      el("strong", null, item.title),
    );
    if (kind === "goal") {
      const done = isCompletedStatus(item.status);
      const pillText = item.status === "archived" ? "已归档" : done ? "已完成" : "进行中";
      const pillCls = item.status === "archived" ? "status-pill archived" : done ? "status-pill done" : "status-pill";
      head.append(el("span", pillCls, pillText));
    }
    card.append(head);
    if (item.preview) card.append(el("p", "dated-record-preview", item.preview));
    return card;
  }

  function groupByMonth(items) {
    const groups = new Map();
    for (const item of items) {
      const key = item.date ? item.date.slice(0, 7) : "长期 / 未按日归档";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }
    return [...groups.entries()];
  }

  function renderDialogBody(kind, items) {
    if (!dialog) return;
    if (!activeFilter) activeFilter = defaultFilterFor(kind, items);
    const byDate = groupByDate(items);
    const kindLabel = kind === "discuss" ? "讨论" : "目标";
    const today = todayIso();

    const header = el("header", "date-picker-header");
    const titleWrap = el("div", "date-picker-title");
    const countText = cachedMeta.truncated
      ? `最近 ${items.length} / ${cachedMeta.total_count} 条 · ${byDate.size} 个日期`
      : `共 ${items.length} 条 · ${byDate.size} 个日期`;
    titleWrap.append(
      el("span", null, `${kindLabel}日历与历史记录`),
      el("small", "tiny", countText),
    );
    const closeBtn = button("×", () => close());
    closeBtn.setAttribute("aria-label", "关闭日历");
    header.append(titleWrap, closeBtn);

    const layout = el("div", "date-picker-layout");

    // Left: interactive month grid
    const calPane = el("section", "calendar-pane");
    const calNav = el("div", "calendar-nav");
    const prevMonth = button("‹", () => {
      if (--viewMonth < 1) {
        viewMonth = 12;
        viewYear--;
      }
      renderDialogBody(kind, cachedItems);
    });
    prevMonth.setAttribute("aria-label", "上个月");
    const nextMonth = button("›", () => {
      if (++viewMonth > 12) {
        viewMonth = 1;
        viewYear++;
      }
      renderDialogBody(kind, cachedItems);
    });
    nextMonth.setAttribute("aria-label", "下个月");
    const monthLabel = el("strong", "calendar-month-label", `${viewYear} 年 ${viewMonth} 月`);
    const jumpToday = button("今天", () => {
      close();
      void actions.changeDate?.(today);
    }, "soft");
    calNav.append(prevMonth, monthLabel, nextMonth, jumpToday);

    const latestDated = items.find((item) => item.date);
    if (latestDated) {
      calNav.append(
        button(
          "最近记录",
          () => {
            const [y, m] = parseYearMonth(latestDated.date);
            viewYear = y;
            viewMonth = m;
            renderDialogBody(kind, cachedItems);
          },
          "soft",
        ),
      );
    }

    const weekdays = el("div", "calendar-weekdays");
    for (const dayName of ["一", "二", "三", "四", "五", "六", "日"]) {
      weekdays.append(el("span", null, dayName));
    }

    const grid = el("div", "calendar-grid");
    const firstWeekday = (new Date(Date.UTC(viewYear, viewMonth - 1, 1)).getUTCDay() + 6) % 7;
    const daysInMonth = new Date(Date.UTC(viewYear, viewMonth, 0)).getUTCDate();
    for (let i = 0; i < firstWeekday; i++) {
      grid.append(el("span", "calendar-pad", ""));
    }
    for (let day = 1; day <= daysInMonth; day++) {
      const iso = `${viewYear}-${String(viewMonth).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
      const dayItems = byDate.get(iso) || [];
      const classes = ["calendar-day"];
      if (dayItems.length) classes.push("has-records");
      if (iso === state.date) classes.push("selected");
      if (iso === today) classes.push("today");

      const cell = button("", () => {
        close();
        void actions.changeDate?.(iso);
      }, classes.join(" "));
      cell.setAttribute("aria-label", dayItems.length ? `${iso} (${dayItems.length} 条记录)` : iso);
      cell.append(el("span", "calendar-day-num", String(day)));
      if (dayItems.length) {
        cell.append(el("span", "calendar-day-dot", dayItems.length > 1 ? String(dayItems.length) : "•"));
        cell.title = dayItems.map((it) => it.title).join(" / ");
      }
      grid.append(cell);
    }

    const legend = el("div", "calendar-legend");
    legend.append(
      el("span", "legend-dot", "有记录"),
      el("span", "legend-selected", "当前日期"),
    );
    calPane.append(calNav, weekdays, grid, legend);

    // Right: anti-bloat filter bar + searchable collapsible month list + pagination
    const listPane = el("section", "dated-records-pane");
    const filterBar = el("div", "records-filter-bar");
    for (const [key, label] of filterOptionsFor(kind)) {
      const pill = button(
        label,
        () => {
          activeFilter = key;
          visibleLimit = PAGE_SIZE;
          renderDialogBody(kind, cachedItems);
        },
        activeFilter === key ? "records-filter-pill active" : "records-filter-pill",
      );
      pill.setAttribute("aria-pressed", activeFilter === key ? "true" : "false");
      filterBar.append(pill);
    }

    const filterInput = el("input");
    filterInput.type = "search";
    filterInput.value = queryText;
    filterInput.placeholder = `按标题、正文或日期筛选${kindLabel}…`;
    filterInput.setAttribute("aria-label", `筛选全部${kindLabel}`);
    const listWrap = el("div", "dated-records-list");

    const paintList = () => {
      listWrap.replaceChildren();
      const q = queryText.trim().toLocaleLowerCase();
      // When typing a keyword, search across all items so older matches are never hidden by the time filter.
      const baseItems = q ? items : applyFilter(kind, items, activeFilter);
      const matched = baseItems.filter((item) => {
        if (!q) return true;
        return [item.date || "长期", item.title, item.preview, item.path].some((v) =>
          String(v || "").toLocaleLowerCase().includes(q),
        );
      });
      if (!matched.length) {
        listWrap.append(
          el("div", "empty", items.length ? `当前筛选下暂无${kindLabel}记录（可点「全部」查看历史）` : `暂无任何${kindLabel}记录`),
        );
        return;
      }
      const slice = matched.slice(0, visibleLimit);
      const monthGroups = groupByMonth(slice);
      monthGroups.forEach(([monthKey, groupItems], idx) => {
        const group = el("details", "month-group");
        group.open = Boolean(q) || idx < 2;
        group.append(el("summary", null, `${monthKey} · ${groupItems.length} 条`));
        const inner = el("div", "month-group-items");
        for (const item of groupItems) {
          inner.append(buildRecordCard(kind, item, pickDated));
        }
        group.append(inner);
        listWrap.append(group);
      });
      if (matched.length > visibleLimit) {
        listWrap.append(
          button(
            `加载更多（还有 ${matched.length - visibleLimit} 条）`,
            () => {
              visibleLimit += PAGE_SIZE;
              paintList();
            },
            "soft",
          ),
        );
      }
    };
    filterInput.oninput = () => {
      queryText = filterInput.value;
      visibleLimit = PAGE_SIZE;
      paintList();
    };
    paintList();
    listPane.append(filterBar, filterInput, listWrap);

    layout.append(calPane, listPane);
    const tipText =
      kind === "discuss"
        ? "防膨胀提示：高价值讨论建议经 /archive 提炼至 drafts/ 审核入 Wiki（支持衰减分层）；旧讨论默认按月折叠且仅展示近期活跃范围。"
        : "防膨胀提示：已完成目标将 frontmatter 的 status 改为 completed 或 archived，即自动从「进行中」列表收起，避免日常视图堆积。";
    dialog.replaceChildren(header, layout, el("div", "date-picker-footer-tip", tipText));
  }

  async function open() {
    if (!dialog) return;
    const kind = currentKind();
    const seq = ++openSeq;
    const [y, m] = parseYearMonth(state.date);
    viewYear = y;
    viewMonth = m;
    queryText = "";
    activeFilter = "";
    visibleLimit = PAGE_SIZE;
    renderDialogBody(kind, cachedItems);
    if (typeof dialog.showModal === "function" && !dialog.open) dialog.showModal();
    else dialog.open = true;

    try {
      const items = await fetchItems(kind);
      if (seq !== openSeq || !dialog.open) return;
      cachedItems = items;
      activeFilter = defaultFilterFor(kind, items);
      renderDialogBody(kind, items);
    } catch (error) {
      if (seq === openSeq) actions.status?.(error.message);
    }
  }

  function close() {
    openSeq++;
    if (!dialog) return;
    if (typeof dialog.close === "function" && dialog.open) dialog.close();
    else dialog.open = false;
  }

  async function renderEmptyDayOverview(container, kind) {
    if (!container) return;
    const seq = ++overviewSeq;
    const targetTab = kind === "discuss" ? "discuss" : "goals";
    const section = el("section", "empty-day-history");
    const kindLabel = kind === "discuss" ? "讨论" : "目标";
    const bar = el("div", "empty-day-history-head");
    bar.append(
      el("strong", null, kind === "goal" ? "进行中的历史目标（跨日期速览）" : "近期历史讨论（跨日期速览）"),
      button("打开日历与完整列表", () => void open(), "soft"),
    );
    const list = el("div", "empty-day-history-list", "正在加载历史记录…");
    section.append(bar, list);
    container.append(section);

    try {
      const items = await fetchItems(kind);
      if (seq !== overviewSeq || state.tab !== targetTab || section.parentNode !== container) return;
      cachedItems = items;
      const defaultKey = defaultFilterFor(kind, items);
      const preferred = applyFilter(kind, items, defaultKey);
      const display = preferred.length ? preferred : items;
      list.replaceChildren();
      if (!display.length) {
        list.append(el("p", "tiny", `知识库中还没有任何历史${kindLabel}记录；点击右上角“新增${kindLabel}”创建第一条。`));
        return;
      }
      for (const item of display.slice(0, 6)) {
        list.append(buildRecordCard(kind, item, pickDated));
      }
      if (items.length > Math.min(6, display.length)) {
        list.append(
          button(`打开全部 ${items.length} 条${kindLabel}（按月折叠）…`, () => void open(), "soft"),
        );
      }
    } catch (error) {
      if (seq === overviewSeq && section.parentNode === container) {
        list.textContent = "历史记录加载失败：" + error.message;
      }
    }
  }

  if (trigger) trigger.onclick = () => void open();
  if (scopeInput && typeof scopeInput.addEventListener === "function") {
    const hijack = (event) => {
      event.preventDefault();
      void open();
    };
    scopeInput.addEventListener("mousedown", hijack);
    scopeInput.addEventListener("click", hijack);
  }
  if (dialog) {
    dialog.oncancel = (event) => {
      event.preventDefault();
      close();
    };
  }

  return {
    open,
    close,
    renderEmptyDayOverview,
    _helpers: { normalizeScopes, groupByDate, applyFilter, isCompletedStatus },
  };
}
