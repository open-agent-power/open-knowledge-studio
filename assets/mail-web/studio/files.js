import { callTimeline } from "./call-trace.js";
// OpenViking-inspired VFS explorer: zero-sidecar L1 directory overview, L2 rendered reading, and scoped search.
export function createFilesView({ dom, state, actions, api }) {
  const { $, el, button } = dom;
  let ticket = 0,
    uri = "oks://",
    currentDirUri = "oks://",
    operation = "overview",
    dirMode = "overview",
    fileMode = "rendered",
    searchText = "",
    limit = 20000,
    offset = 0;

  function destroy() {
    ticket++;
  }

  function parentDirUri(targetUri) {
    const clean = String(targetUri || "oks://").replace(/\/+$/, "");
    if (clean === "oks:" || clean === "oks:/" || clean === "oks://") return "oks://";
    const parts = clean.slice(6).split("/").filter(Boolean);
    if (parts.length <= 1) return "oks://";
    parts.pop();
    return `oks://${parts.join("/")}/`;
  }

  function renderBreadcrumbs(bar, targetUri, onNavigate) {
    bar.replaceChildren();
    bar.append(
      button(
        "oks://",
        () => onNavigate("oks://"),
        targetUri === "oks://" ? "crumb active" : "crumb",
      ),
    );
    const tail = String(targetUri || "oks://").replace(/^oks:\/\//, "").replace(/\/+$/, "");
    if (!tail) return;
    const segments = tail.split("/").filter(Boolean);
    const isDir = String(targetUri).endsWith("/");
    let acc = "oks://";
    segments.forEach((seg, idx) => {
      const last = idx === segments.length - 1;
      acc += (idx === 0 ? "" : "/") + seg;
      const target = last && !isDir ? acc : acc + "/";
      bar.append(el("span", "crumb-sep", "›"));
      bar.append(
        button(
          decodeURIComponent(seg),
          () => onNavigate(target, last && !isDir ? "read" : dirMode),
          last ? "crumb active" : "crumb",
        ),
      );
    });
  }

  async function render() {
    const current = ++ticket;
    let serial = 0;
    const host = el("div", "file-workspace"),
      browser = el("section", "file-browser"),
      detail = el("aside", "call-detail");
    const tools = el("div", "file-tools"),
      breadcrumbs = el("nav", "file-breadcrumbs"),
      searchBar = el("div", "file-search-bar"),
      address = el("input"),
      searchInput = el("input"),
      body = el("div");
    breadcrumbs.setAttribute("aria-label", "虚拟路径导航");
    address.value = uri;
    address.setAttribute("aria-label", "虚拟路径");
    const budget = el("input");
    budget.type = "number";
    budget.min = 1;
    budget.max = 200000;
    budget.value = limit;
    budget.setAttribute("aria-label", "读取字符上限");
    budget.title = "字符上限";
    budget.onchange = () => {
      limit = Math.max(1, Math.min(200000, Number(budget.value) || 20000));
      if (operation === "read" || operation === "compare") void load("read");
    };

    const upBtn = button("↑", () => {
      uri = parentDirUri(uri);
      currentDirUri = uri;
      offset = 0;
      void load(dirMode);
    }, "soft");
    upBtn.title = "返回上一级目录";

    const dirOverviewBtn = button("概览 L1", () => {
      dirMode = "overview";
      uri = currentDirUri;
      offset = 0;
      void load("overview");
    }, dirMode === "overview" ? "soft active" : "soft");
    const dirListBtn = button("列表", () => {
      dirMode = "ls";
      uri = currentDirUri;
      offset = 0;
      void load("ls");
    }, dirMode === "ls" ? "soft active" : "soft");

    tools.append(upBtn, address, budget, button("打开", open, "soft"), dirOverviewBtn, dirListBtn);
    address.onkeydown = (e) => {
      if (e.key === "Enter") void open();
    };

    searchInput.type = "search";
    searchInput.value = searchText;
    searchInput.placeholder = "在当前目录下查找内容或路径…";
    searchInput.setAttribute("aria-label", "在当前目录查找");
    const findBtn = button("查找", () => void runFind(), "soft");
    const clearFindBtn = button("清除", () => {
      searchText = "";
      searchInput.value = "";
      uri = currentDirUri;
      void load(dirMode);
    }, "soft");
    searchInput.onkeydown = (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        void runFind();
      }
    };
    searchBar.append(searchInput, findBtn, clearFindBtn);

    browser.append(tools, breadcrumbs, searchBar, body);
    host.append(browser, detail);
    $("content").append(host);

    function syncDirButtons() {
      dirOverviewBtn.classList.toggle("active", dirMode === "overview" && operation === "overview");
      dirListBtn.classList.toggle("active", dirMode === "ls" && operation === "ls");
    }

    function trace(record) {
      detail.replaceChildren(
        el("strong", null, `${record.operation} · ${record.total_ms.toFixed(3)} ms`),
        el("div", "detail-meta", record.uri),
      );
      detail.append(el("small", "detail-meta", `${record.status} · ${record.output_bytes ?? "—"} B`));
      detail.append(callTimeline(dom, record));
      const attrs = el("details");
      attrs.append(el("summary", null, "输入 / 输出"), el("pre", null, JSON.stringify(record, null, 2)));
      detail.append(attrs);
      if (record.comparison)
        detail.append(
          el(
            "div",
            "detail-meta",
            record.comparison.equivalent
              ? `输出一致 · VFS ${record.comparison.vfs_ms.toFixed(3)} / 直接 ${record.comparison.direct_ms.toFixed(3)} ms · 单次顺序测量`
              : "输出不一致",
          ),
        );
    }

    async function open() {
      uri = address.value.trim() || "oks://";
      offset = 0;
      const requested = uri;
      try {
        const data = await api.request("/api/studio/fs?" + new URLSearchParams({ uri, operation: "stat" }));
        if (current === ticket && requested === uri) {
          if (data.result.type === "directory") {
            currentDirUri = data.result.uri || uri;
            uri = currentDirUri;
            await load(dirMode);
          } else {
            currentDirUri = parentDirUri(data.result.uri || uri);
            await load("read");
          }
        }
      } catch (error) {
        actions.status(error.message);
      }
    }

    async function runFind() {
      const text = searchInput.value.trim();
      if (!text) return;
      searchText = text;
      uri = currentDirUri || "oks://";
      offset = 0;
      await load("find", text);
    }

    async function history(requestNo) {
      const data = await api.request("/api/studio/fs-history");
      if (current !== ticket || requestNo !== serial) return;
      const list = el("div", "call-history");
      list.append(el("strong", null, "历史"));
      for (const record of data.records
        .filter((r) => new Date(r.at).toLocaleDateString("sv-SE") === state.date)
        .slice(-12)
        .reverse())
        list.append(
          button(
            `${record.operation} · ${record.total_ms.toFixed(2)} ms · ${record.uri}`,
            () => trace(record),
            "file-entry",
          ),
        );
      detail.append(list);
    }

    function renderDirectoryList(items) {
      for (const item of items) {
        const row = button("", () => {
          uri = item.uri;
          offset = 0;
          if (item.type === "directory") {
            currentDirUri = item.uri;
            void load(dirMode);
          } else {
            currentDirUri = parentDirUri(item.uri);
            void load("read");
          }
        }, item.abstract ? "file-entry file-overview-entry" : "file-entry");
        const head = el("div", "file-entry-head");
        const prefix = item.type === "directory" ? "▸ " : "· ";
        head.append(el("strong", null, prefix + (item.title || item.name)));
        if (item.title && item.title !== item.name) head.append(el("small", "file-entry-name", item.name));
        row.append(head);
        if (item.abstract) row.append(el("p", "file-abstract", item.abstract));
        body.append(row);
      }
    }

    async function load(nextOperation, findQuery = searchText) {
      const requestNo = ++serial;
      operation = nextOperation;
      const requested = uri;
      address.value = uri;
      syncDirButtons();
      renderBreadcrumbs(breadcrumbs, uri, (targetUri, targetOp = dirMode) => {
        uri = targetUri;
        if (targetOp !== "read") currentDirUri = targetUri;
        offset = 0;
        void load(targetOp);
      });
      try {
        const params = new URLSearchParams({ uri, operation, limit, offset });
        if (operation === "find") params.set("query", findQuery);
        if (operation === "read" && fileMode === "rendered") params.set("render", "html");
        const data = await api.request("/api/studio/fs?" + params);
        if (current !== ticket || requested !== uri || requestNo !== serial) return;
        body.replaceChildren();
        const result = data.result;
        if (operation === "overview" && (result.directories || result.files)) {
          currentDirUri = result.uri || uri;
          const allItems = [...(result.directories || []), ...(result.files || [])];
          if (!allItems.length) body.append(el("div", "empty", "当前目录为空"));
          else renderDirectoryList(allItems);
        } else if (result.entries) {
          currentDirUri = result.uri || uri;
          if (!result.entries.length) body.append(el("div", "empty", "当前目录为空"));
          else renderDirectoryList(result.entries);
        } else if (operation === "find" && Array.isArray(result.matches)) {
          body.append(
            el(
              "div",
              "detail-meta",
              `范围 ${result.uri} · ${result.matches.length} 处匹配${result.truncated ? "（已截断）" : ""}`,
            ),
          );
          if (!result.matches.length) {
            body.append(el("div", "empty", "没有找到匹配内容"));
          } else {
            for (const match of result.matches) {
              const row = button("", () => {
                uri = match.uri;
                currentDirUri = parentDirUri(match.uri);
                offset = 0;
                void load("read");
              }, "file-entry file-overview-entry");
              const head = el("div", "file-entry-head");
              head.append(
                el("strong", null, match.uri),
                el("small", "file-entry-name", match.match === "path" ? "路径" : "正文"),
              );
              row.append(head);
              if (match.snippet) row.append(el("p", "file-abstract", match.snippet));
              body.append(row);
            }
          }
        } else if (typeof result.content === "string") {
          const actionBar = el("div", "file-mode-bar");
          const canRender = typeof data.rendered_html === "string" || uri.toLowerCase().endsWith(".md") || !/\.[a-z0-9]+$/i.test(uri);
          if (canRender) {
            const readBtn = button("阅读 L2", () => {
              if (fileMode === "rendered") return;
              fileMode = "rendered";
              void load("read");
            }, fileMode === "rendered" ? "soft active" : "soft");
            const rawBtn = button("源码", () => {
              if (fileMode === "raw") return;
              fileMode = "raw";
              void load("read");
            }, fileMode === "raw" ? "soft active" : "soft");
            actionBar.append(readBtn, rawBtn);
          }
          actionBar.append(button("同文件对比", () => void load("compare"), "soft"));
          body.append(actionBar);
          if (fileMode === "rendered" && typeof data.rendered_html === "string") {
            const article = el("article", "knowledge-body markdown-body file-rendered");
            article.innerHTML = data.rendered_html;
            body.append(article);
          } else {
            body.append(el("pre", null, result.content));
          }
          if (result.truncated)
            body.append(
              el("small", "detail-meta", `${result.offset}–${result.offset + result.returned_chars} / ${result.total_chars} 字符`),
              button("下一段", () => {
                offset = result.next_offset;
                void load("read");
              }, "soft"),
            );
        } else {
          body.append(el("pre", null, JSON.stringify(result, null, 2)));
        }
        trace(data.trace);
        await history(requestNo);
      } catch (error) {
        if (current === ticket && requestNo === serial) {
          actions.status(error.message);
          await history(requestNo);
        }
      }
    }

    await load(dirMode);
  }
  return { render, destroy };
}
