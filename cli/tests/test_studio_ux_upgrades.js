"use strict";
const { test, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const {
  source,
  moduleUrl,
  deferred,
  settle,
  Element,
} = require("./studio_test_helpers.cjs");

const cleanups = [];
afterEach(() => {
  while (cleanups.length) cleanups.pop()();
});

const all = (node) => [node, ...(node.children?.flatMap(all) || [])];

class Node extends Element {
  showModal() { this.open = true; }
  close() { this.open = false; }
  get firstElementChild() { return this.children[0] || null; }
  constructor(tag) {
    super(tag);
    const classes = () => (this.className || "").split(/\s+/).filter(Boolean);
    this.classList = {
      contains: (name) => classes().includes(name),
      add: (...names) => {
        this.className = [...new Set([...classes(), ...names])].join(" ");
      },
      remove: (...names) => {
        this.className = classes().filter((name) => !names.includes(name)).join(" ");
      },
      toggle: (name, force) => {
        const enabled = force ?? !this.classList.contains(name);
        this.classList[enabled ? "add" : "remove"](name);
        return enabled;
      },
    };
  }
  append(...children) {
    for (const child of children) {
      child.remove();
      child.parentNode = this;
      this.children.push(child);
    }
  }
  replaceChildren(...children) {
    for (const child of this.children) child.parentNode = null;
    this.children = [];
    this._text = this._html = "";
    this.append(...children);
  }
  remove() {
    if (this.parentNode)
      this.parentNode.children = this.parentNode.children.filter((node) => node !== this);
    this.parentNode = null;
  }
  before(node) {
    node.remove();
    node.parentNode = this.parentNode;
    this.parentNode.children.splice(this.parentNode.children.indexOf(this), 0, node);
  }
  set textContent(text) {
    this.replaceChildren();
    this._text = String(text ?? "");
  }
  get textContent() {
    return (this._text || this._html?.replace(/<[^>]*>/g, "") || "") +
      this.children.map((node) => node.textContent).join("");
  }
  set innerHTML(html) {
    this.replaceChildren();
    this._html = html;
  }
  get innerHTML() {
    return this._html || "";
  }
  querySelectorAll(selector) {
    const parts = selector.split(",").map((s) => s.trim());
    return all(this).slice(1).filter((node) =>
      parts.some((part) => {
        const [tag, ...classes] = part.split(".");
        return (!tag || node.tagName.toLowerCase() === tag.toLowerCase()) &&
          classes.every((name) => node.classList.contains(name));
      }),
    );
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function makeDom() {
  const ids = new Map();
  return {
    $(id) {
      if (!ids.has(id)) ids.set(id, new Node("div"));
      return ids.get(id);
    },
    el: (tag, className, text) => Object.assign(new Node(tag), { className, textContent: text }),
    button: (text, onclick, className) => Object.assign(new Node("button"), { textContent: text, onclick, className }),
  };
}

test("VFS files explorer renders L1 overview abstracts, scoped find, breadcrumbs, and L2 HTML toggle", async () => {
  const dom = makeDom();
  const requests = [];
  const state = { tab: "learning", learn: "files", date: "2026-12-06" };
  const api = {
    async request(url) {
      requests.push(url);
      const u = new URL(url, "http://local");
      const op = u.searchParams.get("operation");
      const uri = u.searchParams.get("uri");
      if (u.pathname === "/api/studio/fs-history") return { records: [] };
      if (op === "overview" && uri === "oks://") {
        return {
          result: {
            uri: "oks://",
            directories: [{ name: "wiki", type: "directory", uri: "oks://wiki/" }],
            files: [],
          },
          trace: { operation: "overview", uri: "oks://", total_ms: 1.2, status: "complete", spans: [] },
        };
      }
      if (op === "overview" && uri === "oks://wiki/") {
        return {
          result: {
            uri: "oks://wiki/",
            directories: [],
            files: [
              {
                name: "guide.md",
                type: "file",
                uri: "oks://wiki/guide.md",
                title: "OKS Architecture Guide",
                abstract: "Zero-sidecar L1 directory summary from FTS5.",
              },
            ],
          },
          trace: { operation: "overview", uri: "oks://wiki/", total_ms: 2.1, status: "complete", spans: [] },
        };
      }
      if (op === "find") {
        return {
          result: {
            uri: "oks://wiki/",
            query: u.searchParams.get("query"),
            matches: [{ uri: "oks://wiki/guide.md", match: "content", snippet: "L1 summary detail" }],
            truncated: false,
          },
          trace: { operation: "find", uri: "oks://wiki/", total_ms: 3.4, status: "complete", spans: [] },
        };
      }
      if (op === "read") {
        return {
          result: { uri, content: "# Guide\n\nBody text", offset: 0, returned_chars: 18, total_chars: 18, truncated: false },
          rendered_html: "<h1>Guide</h1><p>Body text</p>",
          trace: { operation: "read", uri, total_ms: 1.5, status: "complete", spans: [] },
        };
      }
      return { result: {}, trace: { operation: op || "stat", uri, total_ms: 0.5, status: "complete", spans: [] } };
    },
  };
  const code = source("studio/files.js")
    .replace(/^import\s+[\s\S]*?\s+from\s+["'][^"']+["'];\r?\n/gm, "")
    .replace("export function createFilesView", "function createFilesView");
  const sandbox = { URLSearchParams, Date, Math, Number, Array, Object, String, callTimeline: () => new Node("div") };
  vm.runInNewContext(code + "\nthis.createFilesView = createFilesView;", sandbox);
  const view = sandbox.createFilesView({ dom, state, actions: { status() {} }, api });
  cleanups.push(() => view.destroy());

  await view.render();
  assert.ok(requests[0].includes("operation=overview"));
  const wikiBtn = all(dom.$("content")).find((n) => n.tagName === "button" && n.textContent.includes("wiki"));
  assert.ok(wikiBtn);
  wikiBtn.onclick();
  await settle();

  assert.match(dom.$("content").textContent, /OKS Architecture Guide/);
  assert.match(dom.$("content").textContent, /Zero-sidecar L1 directory summary/);

  // Scoped find under oks://wiki/
  const searchInput = all(dom.$("content")).find((n) => n.tagName === "input" && n.type === "search");
  const findBtn = all(dom.$("content")).find((n) => n.tagName === "button" && n.textContent === "查找");
  searchInput.value = "L1";
  await findBtn.onclick();
  await settle();
  assert.ok(requests.some((r) => r.includes("operation=find") && r.includes("uri=oks%3A%2F%2Fwiki%2F")));

  // Click match to open L2 HTML view, then toggle raw source
  const hitBtn = all(dom.$("content")).find((n) => n.tagName === "button" && n.textContent.includes("oks://wiki/guide.md"));
  assert.ok(hitBtn);
  hitBtn.onclick();
  await settle();
  const article = dom.$("content").querySelector("article.file-rendered");
  assert.ok(article);
  assert.equal(article.innerHTML, "<h1>Guide</h1><p>Body text</p>");

  const rawBtn = all(dom.$("content")).find((n) => n.tagName === "button" && n.textContent === "源码");
  assert.ok(rawBtn);
  rawBtn.onclick();
  await settle();
  const pre = dom.$("content").querySelector("pre");
  assert.ok(pre && pre.textContent.includes("# Guide"));
});

test("Knowledge view supports query return, abstention banner, wide toggle, backlinks, and openByPath", async () => {
  const dom = makeDom();
  const map = {
    domains: [{
      id: "computing", label: "Computing",
      clusters: [{
        id: "db", label: "DB",
        points: [
          { id: "p1", kind: "wiki", path: "wiki/computing/db/target.md", title: "Target Page", body: "" },
          { id: "p2", kind: "wiki", path: "wiki/computing/db/source.md", title: "Source Referrer", body: "", relations: [{ target_id: "p1", resolved: true, type: "enriches", type_label: "补充" }] },
        ],
      }],
    }],
    materials: [],
    edges: [{ a: "p1", b: "p2", type: "enriches", type_label: "补充", claims: [{ from: "p2", to: "p1" }] }],
  };
  let queryCall = 0;
  const api = {
    async request(url, options) {
      if (url === "/api/mail/knowledge-map") return map;
      if (url === "/api/studio/usage") return { entries: [], warnings: [] };
      if (url === "/api/studio/skills") return { skills: [], warnings: [] };
      if (url === "/api/studio/contexts") return { entries: [], edges: [], warnings: [] };
      if (url.startsWith("/api/studio/activity")) return { queried_paths: [], used_slugs: [] };
      if (url === "/api/workspace/query") {
        queryCall++;
        if (queryCall === 1) {
          return {
            knowledge: [{
              slug: "target",
              uri: "oks://wiki/computing/db/target.md",
              title: "Target Page",
              domain: "computing",
              relevance: 14.5,
              body_preview: "Exact solution snippet for target problem.",
              reasons: ["title", "tags"],
            }],
            diagnostics: { actual_backends: ["fts5"], abstained: false },
          };
        }
        return {
          knowledge: [],
          diagnostics: { actual_backends: ["fts5"], abstained: true, min_score: 12.0, score_summary: { top_score: 4.1 } },
        };
      }
      if (url.startsWith("/api/mail/memory/item")) {
        return { body_html: "<h2>One</h2><p>a</p><h2>Two</h2><p>b</p><h2>Three</h2><p>c</p>" };
      }
      return {};
    },
  };
  const model = await import(moduleUrl(source("studio/knowledge-model.js")));
  const state = { tab: "learning", learn: "graph", date: "2026-12-06", pendingNodePath: null };
  const sandbox = {
    ...model,
    URLSearchParams, performance, Date, Math, Set, Map, Array, Object, String, Number,
    document: { hidden: false, createElementNS: (_, tag) => new Node(tag) },
    setInterval: () => 1,
    clearInterval: () => {},
    drawGraph: () => () => {},
    callTimeline: () => new Node("div"),
    showWorkflow: () => {},
    createDraftReader: () => ({ open() {}, close() {} }),
  };
  const code = source("studio/knowledge.js")
    .replace(/^import\s+[\s\S]*?\s+from\s+["'][^"']+["'];\r?\n/gm, "")
    .replace("export function createKnowledgeView", "function createKnowledgeView");
  vm.runInNewContext(code + "\nthis.createKnowledgeView = createKnowledgeView;", sandbox);
  const view = sandbox.createKnowledgeView({ dom, state, actions: { status() {}, canLeave: () => true }, api });
  cleanups.push(() => view.destroy());

  await view.render();
  const aside = dom.$("content").querySelector("aside");
  const shell = dom.$("content").querySelector(".knowledge-map");
  const searchInput = all(dom.$("content")).find((n) => n.tagName === "input" && n.type === "search");
  const queryBtn = all(dom.$("content")).find((n) => n.tagName === "button" && n.textContent === "Query");

  // 1. Run query and inspect rich hit card (trigger oninput like real browser typing)
  searchInput.value = "Target";
  searchInput.oninput();
  await queryBtn.onclick();
  assert.match(aside.textContent, /Exact solution snippet/);
  assert.match(aside.textContent, /title · tags/);

  // 2. Click hit -> reader opens with Back button, Wide toggle, and incoming Backlink
  const hitBtn = all(aside).find((n) => n.tagName === "button" && n.className?.includes("query-hit-card"));
  await hitBtn.onclick();
  assert.match(aside.textContent, /反向关联 \(1\)/);
  assert.match(aside.textContent, /Source Referrer/);

  const wideBtn = all(aside).find((n) => n.tagName === "button" && n["aria-label"] === "切换宽屏阅读");
  wideBtn.onclick();
  assert.equal(shell.classList.contains("wide-detail"), true);

  const backBtn = all(aside).find((n) => n.tagName === "button" && n.textContent.includes("返回搜索结果"));
  assert.ok(backBtn);
  // Jumping via backlink from filtered query mode must keep reader open (not auto-closed)
  const backlinkBtn = all(aside).find((n) => n.tagName === "button" && n.textContent.includes("Source Referrer"));
  assert.ok(backlinkBtn);
  await backlinkBtn.onclick();
  assert.equal(aside.hidden, false);
  assert.match(aside.textContent, /Source Referrer/);
  const backBtn2 = all(aside).find((n) => n.tagName === "button" && n.textContent.includes("返回搜索结果"));
  assert.ok(backBtn2);
  backBtn2.onclick();
  assert.match(aside.textContent, /Exact solution snippet/);

  // 3. Abstention query renders clear banner
  searchInput.value = "Unrelated";
  await queryBtn.onclick();
  assert.match(aside.textContent, /已拒答：全部候选低于阈值 min_score=12/);
  assert.match(aside.textContent, /4\.10/);

  // 4. openByPath jumps directly to requested page with parent back button + breadcrumb
  await view.openByPath("wiki/computing/db/source.md");
  assert.match(aside.textContent, /Source Referrer/);
  const crumbs = all(aside).filter((n) => n.tagName === "button" && n.className?.includes("reader-crumb"));
  assert.ok(crumbs.length >= 2, "deep node must render ancestor breadcrumb trail");
  const upBtn = all(aside).find((n) => n.tagName === "button" && n.textContent.includes("上一级"));
  assert.ok(upBtn, "deep node must offer a back-to-parent button");

  // 5. Clicking parent navigates up and shows history back button; drilling into child and clicking ← 返回 returns to parent
  await upBtn.onclick();
  const childBtn = all(aside).find((n) => n.tagName === "button" && n.className?.includes("knowledge-child") && n.textContent.includes("Target Page"));
  assert.ok(childBtn, "parent group should list child items");
  await childBtn.onclick();
  assert.match(aside.textContent, /Target Page/);
  const histBackBtn = all(aside).find((n) => n.tagName === "button" && n.textContent === "← 返回");
  assert.ok(histBackBtn, "drilling into child must render ← 返回 history button");
  await histBackBtn.onclick();
  assert.ok(
    all(aside).some((n) => n.tagName === "button" && n.className?.includes("knowledge-child") && n.textContent.includes("Target Page")),
    "clicking ← 返回 should return to parent folder listing",
  );
});

test("Quick search Cmd+K palette searches, shows snippets/abstention, and jumps to reader", async () => {
  const dom = makeDom();
  const docListeners = {};
  const openedNodes = [];
  const dialog = dom.$("quickSearchDialog");
  dialog.open = false;
  dialog.showModal = function () { this.open = true; };
  dialog.close = function () { this.open = false; };
  const state = { tab: "discuss", learn: "graph", pendingNodePath: null };
  const api = {
    async request(url, options) {
      const body = JSON.parse(options.body);
      if (body.query === "empty") {
        return {
          knowledge: [],
          diagnostics: { actual_backends: ["fts5"], abstained: true, min_score: 10.0, score_summary: { top_score: 2.5 } },
        };
      }
      return {
        knowledge: [
          {
            slug: "alpha",
            file_path: "wiki/computing/concepts/alpha.md",
            title: "Alpha Pattern",
            domain: "computing",
            relevance: 19.2,
            body_preview: "Fast indexing summary",
            score_components: { node: { index: 1 }, injection_boost: 1.5 },
          },
        ],
        diagnostics: { actual_backends: ["fts5"], abstained: false },
      };
    },
  };
  const code = source("studio/quick-search.js").replace("export function createQuickSearch", "function createQuickSearch");
  const sandbox = {
    performance, Array, Object, String, Number, JSON,
    document: {
      addEventListener(type, fn) { docListeners[type] = fn; },
      removeEventListener(type) { delete docListeners[type]; },
    },
  };
  vm.runInNewContext(code + "\nthis.createQuickSearch = createQuickSearch;", sandbox);
  const quick = sandbox.createQuickSearch({
    dom, state, api,
    actions: {
      canLeave: () => true,
      openKnowledgeNode: async (target) => { openedNodes.push(target); },
    },
  });
  cleanups.push(() => quick.destroy());

  // Open via Cmd+K
  docListeners.keydown({ metaKey: true, key: "k", preventDefault() {} });
  assert.equal(dialog.open, true);

  const input = dialog.querySelector("input");
  const form = dialog.querySelector("form");
  input.value = "alpha";
  await form.onsubmit({ preventDefault() {} });
  await settle();
  assert.match(dialog.textContent, /Alpha Pattern/);
  assert.match(dialog.textContent, /Fast indexing summary/);
  assert.doesNotMatch(dialog.textContent, /\[object Object\]/);
  assert.match(dialog.textContent, /节点 #2/);

  // Press Enter while first item active -> jumps and closes
  input.onkeydown({ key: "Enter", preventDefault() {} });
  await settle();
  assert.deepEqual(openedNodes, ["wiki/computing/concepts/alpha.md"]);
  assert.equal(dialog.open, false);

  // Abstention state inside quick search
  quick.open("empty");
  await form.onsubmit({ preventDefault() {} });
  await settle();
  assert.match(dialog.textContent, /已拒答：全部候选低于阈值 min_score=10/);
});


test("Date picker renders month calendar with active-day dots, filters history, and populates empty days", async () => {
  const dom = makeDom();
  const dialog = dom.$("datePickerDialog");
  dialog.open = false;
  dialog.showModal = function () { this.open = true; };
  dialog.close = function () { this.open = false; };
  const dateChanges = [];
  const selectedRecords = [];
  const scopeListeners = {};
  dom.$("scope").addEventListener = (type, fn) => { scopeListeners[type] = fn; };

  const state = { tab: "discuss", discuss: "history", date: "2026-12-06" };
  const api = {
    async request(url) {
      assert.match(url, /\/api\/studio\/scopes\?kind=discuss/);
      return {
        scopes: [
          {
            path: "profiles/discuss/2026/12/03",
            files: [{ path: "profiles/discuss/2026/12/03/a.md", title: "FTS5 Tradeoff", date: "2026-12-03", preview: "Measure before merging" }],
          },
          {
            path: "profiles/discuss/2026/12/05",
            files: [{ path: "profiles/discuss/2026/12/05/b.md", title: "Web UX Review", date: "2026-12-05", preview: "Need calendar picker" }],
          },
        ],
      };
    },
  };
  const code = source("studio/date-picker.js").replace("export function createDatePicker", "function createDatePicker");
  const sandbox = { URLSearchParams, Date, Map, Set, Array, Object, String, Number };
  vm.runInNewContext(code + "\nthis.createDatePicker = createDatePicker;", sandbox);
  const picker = sandbox.createDatePicker({
    dom, state, api,
    actions: {
      status() {},
      changeDate: async (d) => { dateChanges.push(d); },
      selectDatedRecord: async (d, p) => { selectedRecords.push({ d, p }); },
      inspect: async () => {},
    },
  });

  // Clicking #scope opens calendar dialog and suppresses native popup
  let prevented = false;
  scopeListeners.click({ preventDefault() { prevented = true; } });
  await settle();
  assert.equal(prevented, true);
  assert.equal(dialog.open, true);

  // Calendar marks 2026-12-03 and 2026-12-05 with .has-records
  const markedDays = dialog.querySelectorAll("button.calendar-day.has-records");
  assert.equal(markedDays.length, 2);

  // Filter cross-day list by keyword and click match -> calls selectDatedRecord
  const searchInput = dialog.querySelector("input");
  searchInput.value = "calendar";
  searchInput.oninput();
  const matchedCards = dialog.querySelectorAll("button.dated-record-card");
  assert.equal(matchedCards.length, 1);
  assert.match(matchedCards[0].textContent, /Web UX Review/);
  matchedCards[0].onclick();
  await settle();
  assert.deepEqual(selectedRecords, [{ d: "2026-12-05", p: "profiles/discuss/2026/12/05/b.md" }]);
  assert.equal(dialog.open, false);

  // Clicking a calendar cell calls changeDate cleanly
  await picker.open();
  await settle();
  const day3 = dialog.querySelectorAll("button.calendar-day.has-records").find((b) => b.textContent.includes("3"));
  day3.onclick();
  await settle();
  assert.deepEqual(dateChanges, ["2026-12-03"]);

  // Empty day overview renders cross-day cards
  const container = dom.$("content");
  await picker.renderEmptyDayOverview(container, "discuss");
  assert.match(container.textContent, /近期历史讨论/);
  assert.match(container.textContent, /FTS5 Tradeoff/);
});

test("Date picker anti-bloat filters split active vs completed goals, fold months, and paginate >20 items", async () => {
  const dom = makeDom();
  const dialog = dom.$("datePickerDialog");
  dialog.open = false;
  dialog.showModal = function () { this.open = true; };
  dialog.close = function () { this.open = false; };
  const state = { tab: "goals", date: "2026-12-06" };
  const files = Array.from({ length: 22 }, (_, i) => {
    const day = String((i % 20) + 1).padStart(2, "0");
    const month = i < 15 ? "12" : "09";
    return {
      path: `profiles/goals/2026/${month}/${day}/g-${i}.md`,
      title: `Goal ${i}`,
      date: `2026-${month}-${day}`,
      preview: `Task ${i}`,
      status: i === 21 ? "completed" : "active",
    };
  });
  const api = {
    async request() {
      return { total_count: 22, truncated: false, scopes: [{ path: "profiles/goals", files }] };
    },
  };
  const code = source("studio/date-picker.js").replace("export function createDatePicker", "function createDatePicker");
  const sandbox = { URLSearchParams, Date, Map, Set, Array, Object, String, Number };
  vm.runInNewContext(code + "\nthis.createDatePicker = createDatePicker;", sandbox);
  const picker = sandbox.createDatePicker({
    dom, state, api,
    actions: { status() {}, changeDate: async () => {}, selectDatedRecord: async () => {}, inspect: async () => {} },
  });

  await picker.open();
  await settle();
  // Active filter defaults to showing active goals only (21 active), paginated at 20 with "加载更多"
  assert.equal(dialog.querySelectorAll("button.dated-record-card").length, 20);
  const loadMoreBtn = dialog.querySelectorAll("button").find((b) => b.textContent.includes("加载更多"));
  assert.ok(loadMoreBtn);
  loadMoreBtn.onclick();
  assert.equal(dialog.querySelectorAll("button.dated-record-card").length, 21);

  // Switch filter pill to 已完成 / 归档 -> only Goal 21 remains
  const donePill = dialog.querySelectorAll("button.records-filter-pill").find((b) => b.textContent.includes("已完成"));
  assert.ok(donePill);
  donePill.onclick();
  const cards = dialog.querySelectorAll("button.dated-record-card");
  assert.equal(cards.length, 1);
  assert.match(cards[0].textContent, /Goal 21/);
});


test("graph-text wrapLabel breaks on word/hyphen boundaries instead of mid-word", async () => {
  const { wrapLabel } = await import(moduleUrl(source("studio/graph-text.js")));
  const lines = wrapLabel("OKS Studio Triple-Layer Architecture", 22, 3);
  assert.ok(lines.length >= 2);
  assert.ok(!lines.some((line) => line.endsWith("Laye")), `Unexpected mid-word split: ${JSON.stringify(lines)}`);
  assert.ok(!lines.some((line) => line.startsWith("r ")), `Unexpected orphan letter: ${JSON.stringify(lines)}`);
});

test("Quick search Cmd+K supports cross-bucket 讨论/目标 search and jumps directly", async () => {
  const dom = makeDom();
  const docListeners = {};
  const jumped = [];
  const dialog = dom.$("quickSearchDialog");
  dialog.open = false;
  dialog.showModal = function () { this.open = true; };
  dialog.close = function () { this.open = false; };
  const state = { tab: "learning", learn: "graph", pendingNodePath: null };
  const api = {
    async request(url) {
      if (url.includes("/api/studio/scopes?kind=discuss")) {
        return {
          scopes: [{
            path: "profiles/discuss/2026/12/05",
            files: [{ path: "profiles/discuss/2026/12/05/ux.md", title: "Obsidian Media UX", date: "2026-12-05", preview: "Archive images cleanly", status: "active" }],
          }],
        };
      }
      return { knowledge: [], diagnostics: { actual_backends: ["fts5"] } };
    },
  };
  const code = source("studio/quick-search.js").replace("export function createQuickSearch", "function createQuickSearch");
  const sandbox = {
    URLSearchParams, performance, Array, Object, String, Number, JSON, Set,
    document: {
      addEventListener(type, fn) { docListeners[type] = fn; },
      removeEventListener(type) { delete docListeners[type]; },
    },
  };
  vm.runInNewContext(code + "\nthis.createQuickSearch = createQuickSearch;", sandbox);
  const quick = sandbox.createQuickSearch({
    dom, state, api,
    actions: {
      canLeave: () => true,
      openDatedRecordFromSearch: async (tab, date, path) => { jumped.push({ tab, date, path }); },
    },
  });
  cleanups.push(() => quick.destroy());

  quick.open();
  const discussBtn = dialog.querySelectorAll("button.records-filter-pill").find((b) => b.textContent === "讨论");
  assert.ok(discussBtn);
  discussBtn.onclick();
  const input = dialog.querySelector("input");
  const form = dialog.querySelector("form");
  input.value = "Obsidian";
  await form.onsubmit({ preventDefault() {} });
  await settle();
  assert.match(dialog.textContent, /Obsidian Media UX/);
  const hitBtn = dialog.querySelector("button.quick-search-item");
  hitBtn.onclick();
  await settle();
  assert.deepEqual(jumped, [{ tab: "discuss", date: "2026-12-05", path: "profiles/discuss/2026/12/05/ux.md" }]);
});
