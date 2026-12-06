// Interactive month calendar + searchable cross-day history browser for 讨论 & 目标.
export function createDatePicker({ dom, state, actions, api }) {
  const { $, el, button } = dom;
  const dialog = $("datePickerDialog");
  const trigger = $("openDatePicker");
  const scopeInput = $("scope");

  let viewYear = 0;
  let viewMonth = 0; // 1..12
  let queryText = "";
  let openSeq = 0;
  let overviewSeq = 0;
  let cachedItems = [];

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

  async function fetchItems(kind) {
    const data = await api.request("/api/studio/scopes?" + new URLSearchParams({ kind }));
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

  function buildRecordCard(item, onPick) {
    const card = button("", () => void onPick(item), "dated-record-card");
    const head = el("div", "dated-record-head");
    head.append(
      el("span", item.date ? "dated-badge" : "dated-badge evergreen", item.date || "长期"),
      el("strong", null, item.title),
    );
    card.append(head);
    if (item.preview) card.append(el("p", "dated-record-preview", item.preview));
    return card;
  }

  function renderDialogBody(kind, items) {
    if (!dialog) return;
    const byDate = groupByDate(items);
    const kindLabel = kind === "discuss" ? "讨论" : "目标";
    const today = todayIso();

    const header = el("header", "date-picker-header");
    const titleWrap = el("div", "date-picker-title");
    titleWrap.append(
      el("span", null, `${kindLabel}日历与历史记录`),
      el("small", "tiny", `共 ${items.length} 条 · ${byDate.size} 个日期`),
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
    const firstWeekday = (new Date(Date.UTC(viewYear, viewMonth - 1, 1)).getUTCDay() + 6) % 7; // Mon=0..Sun=6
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

    // Right: searchable cross-day list
    const listPane = el("section", "dated-records-pane");
    const filterInput = el("input");
    filterInput.type = "search";
    filterInput.value = queryText;
    filterInput.placeholder = `按标题、正文或日期筛选全部${kindLabel}…`;
    filterInput.setAttribute("aria-label", `筛选全部${kindLabel}`);
    const listWrap = el("div", "dated-records-list");

    const paintList = () => {
      listWrap.replaceChildren();
      const q = queryText.trim().toLocaleLowerCase();
      const matched = items.filter((item) => {
        if (!q) return true;
        return [item.date || "长期", item.title, item.preview, item.path].some((v) =>
          String(v || "").toLocaleLowerCase().includes(q),
        );
      });
      if (!matched.length) {
        listWrap.append(
          el("div", "empty", items.length ? `没有匹配“${queryText.trim()}”的历史记录` : `暂无任何${kindLabel}记录`),
        );
        return;
      }
      for (const item of matched) {
        listWrap.append(buildRecordCard(item, pickDated));
      }
    };
    filterInput.oninput = () => {
      queryText = filterInput.value;
      paintList();
    };
    paintList();
    listPane.append(filterInput, listWrap);

    layout.append(calPane, listPane);
    dialog.replaceChildren(header, layout);
  }

  async function open() {
    if (!dialog) return;
    const kind = currentKind();
    const seq = ++openSeq;
    const [y, m] = parseYearMonth(state.date);
    viewYear = y;
    viewMonth = m;
    queryText = "";
    renderDialogBody(kind, cachedItems);
    if (typeof dialog.showModal === "function" && !dialog.open) dialog.showModal();
    else dialog.open = true;

    try {
      const items = await fetchItems(kind);
      if (seq !== openSeq || !dialog.open) return;
      cachedItems = items;
      // If current month has zero entries but another month does, keep selected month visible cleanly; user has "最近记录" jump button.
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
      el("strong", null, `全部历史${kindLabel}（跨日期速览）`),
      button("打开日历与完整列表", () => void open(), "soft"),
    );
    const list = el("div", "empty-day-history-list", "正在加载历史记录…");
    section.append(bar, list);
    container.append(section);

    try {
      const items = await fetchItems(kind);
      if (seq !== overviewSeq || state.tab !== targetTab || section.parentNode !== container) return;
      cachedItems = items;
      list.replaceChildren();
      if (!items.length) {
        list.append(el("p", "tiny", `知识库中还没有任何历史${kindLabel}记录；点击右上角“新增${kindLabel}”创建第一条。`));
        return;
      }
      for (const item of items.slice(0, 8)) {
        list.append(buildRecordCard(item, pickDated));
      }
      if (items.length > 8) {
        list.append(
          button(`查看全部 ${items.length} 条${kindLabel}…`, () => void open(), "soft"),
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
    // Exposed for unit testing date helpers cleanly
    _helpers: { normalizeScopes, groupByDate },
  };
}
