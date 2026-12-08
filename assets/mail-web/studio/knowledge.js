import { drawGraph } from "./graph.js";
import { callTimeline } from './call-trace.js';
import { showWorkflow } from './workflow.js';
import { createDraftReader } from './draft-reader.js';
import {
  knowledgeTree,
  projectKnowledge,
  projectQuery,
  usageColor,
  nodeHue,
  findNode,
  revealNode,
  mapQueryHits,
  categoryLabels, nodeCategory, nodeSize, filterKnowledge, subtreeIds, knowledgeOverview,
} from "./knowledge-model.js";

// Reuse the full-document readers already used by the knowledge workspace.
function documentRoute(node) {
  if (node.type === 'wiki') return '/api/mail/memory/item?' + new URLSearchParams({path:node.path});
  if (['raw','drafts'].includes(node.type)) return '/api/studio/draft-reader?' + new URLSearchParams({path:node.path});
  if (node.type === 'team') return '/api/studio/library-document?' + new URLSearchParams({
    library:node.library_id || node.id.slice(5).split('/')[0],
    path:node.source_path || node.path,revision:node.revision});
  return '/api/studio/file?' + new URLSearchParams({path:node.path});
}

export function createKnowledgeView({ dom, state, actions, api }) {
  const { $, el, button } = dom;
  let dispose = () => {},
    timer = null,
    ticket = 0,
    expanded = new Set(),
    depth = 1,
    hits = [],
    queryMode = false,
    querySequence = 0,
    query = "",
    selected = null,
    readSequence = 0,
    reviewReader = null,
    reviewDialog = null,
    lastQuery = null,
    navHistory = [],
    wideDetail = false;
  function destroy() {
    reviewReader?.close();
    reviewDialog?.remove();
    reviewReader = reviewDialog = null;
    navHistory = [];
    ticket++;
    readSequence++;
    dispose();
    dispose = () => {};
    clearInterval(timer);
  }
  async function render() {
    destroy();
    const current = ticket;
    const shell = el("div", "knowledge-map"),
      stage = el("div", "graph-stage knowledge-stage"),
      aside = el("aside", "knowledge-detail");
    aside.hidden = true;
    aside.setAttribute("aria-label", "知识详情");
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-label", "知识、草稿与技能分层图谱");
    svg.setAttribute("role", "group");
    stage.append(svg);
    const tools = el("div", "knowledge-controls"),
      search = el("input");
    const categories = new Set(Object.keys(categoryLabels)), hidden = new Set();
    let only = null, visibleState = 'all', selection = [];
    search.type = "search";
    search.placeholder = "搜索";
    search.value = query;
    search.setAttribute("aria-label", "搜索图谱");
    const reset = button("重置", () => {
      readSequence++;
      expanded.clear();
      depth = 1;
      selected = null;
      lastQuery = null;
      navHistory = [];
      wideDetail = false;
      shell.classList.remove("wide-detail");
      querySequence++; query = ''; queryMode = false; hits = []; search.value = ''; info.textContent = '';
      hidden.clear(); only = null; selection = []; visibleState = 'all';
      categories.clear(); Object.keys(categoryLabels).forEach(k => categories.add(k));
      stateFilter.value = 'all';
      filters.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', 'true'));
      selectionTools.hidden = true;
      aside.hidden = true;
      shell.classList.remove("with-detail");
      paint();
    });
    const run = button("Query", runQuery, "soft");
    run.title = "执行现有 Wiki 召回；耗时包含请求往返";
    const info = el("span", "query-status");
    info.setAttribute("role", "status");
    tools.append(search, run, reset, info);
    stage.append(tools);
    const filters = el('div', 'knowledge-filters');
    for (const [kind, label] of Object.entries(categoryLabels)) {
      const b = button(label, () => {
        categories.has(kind) ? categories.delete(kind) : categories.add(kind);
        b.setAttribute('aria-pressed', String(categories.has(kind))); paint();
      });
      b.setAttribute('aria-pressed', 'true');
      b.style.setProperty('--category-color', kind === 'raw' ? '#7d8a9d' : `hsl(${nodeHue({type:kind})} 48% 49%)`);
      filters.append(b);
    }
    const stateFilter = el('select');
    stateFilter.setAttribute('aria-label','图谱状态');
    for (const [value, label] of [['all','全部'],['pending','待审核'],['used','已使用']]) {
      const option = el('option', null, label); option.value = value; stateFilter.append(option);
    }
    stateFilter.onchange = () => {visibleState = stateFilter.value; paint();};
    filters.append(stateFilter);
    stage.append(filters);
    const selectionTools = el('div', 'knowledge-selection'); selectionTools.hidden = true;
    const selectedIds = () => new Set(selection.flatMap(subtreeIds));
    selectionTools.append(button('仅看选中', () => {only = selectedIds(); selectionTools.hidden=true; paint();}), button('隐藏选中', () => {selectedIds().forEach(id => hidden.add(id)); selectionTools.hidden=true; paint();}));
    stage.append(selectionTools);
    const legend = el('div','knowledge-key','颜色 · 类型　深浅 · 显式使用　大小 · 条目数　虚线 · 待审核');
    stage.append(legend);
    const zoom = el("div", "graph-tools");
    stage.append(zoom);
    shell.append(stage, aside);
    $("content").append(shell);
    let map,
      usage,
      skills,
      contexts,
      activity = {queried_paths:[],used_slugs:[]},
      roots = [],
      signature = "";
    function paint() {
      if (!map) return;
      selection = []; selectionTools.hidden = true;
      dispose();
      const relations = [...map.edges, ...(contexts?.edges || [])];
      const filtered = filterKnowledge(roots, {categories, state:visibleState, hidden, only});
      const projection = queryMode
        ? projectQuery(filtered, hits, relations)
        : projectKnowledge(filtered, expanded, depth, query, relations);
      if (selected && !projection.nodes.some((n) => n.id === selected)) {
        selected = null;
        aside.hidden = true;
        shell.classList.remove("with-detail");
      }
      const maxUses = Math.max(1, ...projection.nodes.filter(n => !n.children).map((n) => n.uses));
      dispose = drawGraph(
        svg,
        projection.nodes,
        projection.edges,
        zoom,
        select,
        {
          button,
          entry: selected,
          showEdgeLabels: false,
          nodeFill: (n) => nodeCategory(n) === 'raw' ? '#d0d6df' : usageColor(n.uses, maxUses, false, nodeHue(n)),
          nodeRadius: nodeSize,
          nodeDashed: (n) => n.pending,
          nodeRegion: nodeCategory,
          regionColor: (n) => `hsl(${nodeHue(n)} 45% 78%)`,
          separated: true,
          screenSize: true,
          insetTop: 110,
          insetBottom: 35,
          onLasso: nodes => {
            selection = nodes;
            selectionTools.hidden = !nodes.length;
            selectionTools.setAttribute('aria-label', `已圈选 ${nodes.length} 个节点`);
          },
        },
      );
      for (const n of svg.querySelectorAll(".studio-node")) {
        const node = projection.nodes.find((item) => item.id === n.dataset.id);
        n.querySelector("title").textContent =
          `${node.title} · 显式使用 ${node.uses}${node.pending ? " · 待审核" : ""}`;
        n.classList.toggle("selected", node.id === selected);
        n.classList.toggle("pending-node", node.pending || node.has_pending);
        n.classList.toggle('day-active', activity.queried_paths.includes(node.path) || activity.used_slugs.includes(node.path?.split('/').pop().replace(/\.md$/,'')));
        n.classList.toggle(
          "query-hit",
          hits.some((h) => h.nodeId === node.id),
        );
      }
    }
    function findAncestors(items, targetId, chain = []) {
      for (const item of items) {
        if (item.id === targetId) return chain;
        if (item.children) {
          const found = findAncestors(item.children, targetId, [...chain, item]);
          if (found) return found;
        }
      }
      return null;
    }
    async function select(node, options = {}) {
      if (current !== ticket) return;
      const { fromHistory = false, keepExpanded = false } = options;
      const sequence = ++readSequence;
      let article = null;
      if (!fromHistory && selected && selected !== node.id) {
        if (navHistory[navHistory.length - 1] !== selected) {
          navHistory.push(selected);
          if (navHistory.length > 50) navHistory.shift();
        }
      }
      if (queryMode && !hits.some((h) => h.nodeId === node.id)) {
        queryMode = false;
        query = "";
      } else if (query && !node.children) {
        const qLower = query.trim().toLocaleLowerCase();
        const selfMatches = [node.title, node.path, ...(node.tags || [])].some((v) =>
          String(v || "").toLocaleLowerCase().includes(qLower),
        );
        if (!selfMatches) query = "";
      }
      revealNode(roots, node.id, expanded);
      selected = node.id;
      aside.hidden = false;
      shell.classList.add("with-detail");
      aside.replaceChildren();
      aside.scrollTop = 0;
      const heading = el("header"),
        close = button("×", () => {
          readSequence++;
          selected = null;
          navHistory = [];
          wideDetail = false;
          shell.classList.remove("wide-detail");
          aside.hidden = true;
          shell.classList.remove("with-detail");
          paint();
        });
      close.setAttribute("aria-label", "关闭详情");
      const headerActions = el("div", "detail-header-actions");
      if (!node.children) {
        const expandBtn = button(wideDetail ? "恢复分栏" : "展开阅读", () => {
          wideDetail = !wideDetail;
          shell.classList.toggle("wide-detail", wideDetail);
          expandBtn.textContent = wideDetail ? "恢复分栏" : "展开阅读";
        }, "soft");
        expandBtn.setAttribute("aria-label", "切换宽屏阅读");
        headerActions.append(expandBtn);
      }
      headerActions.append(close);
      heading.append(el("h2", null, node.title), headerActions);
      aside.append(heading);
      const ancestors = findAncestors(roots, node.id) || [];
      const parentNode = ancestors.length ? ancestors[ancestors.length - 1] : null;
      while (navHistory.length && !findNode(roots, navHistory[navHistory.length - 1])) {
        navHistory.pop();
      }
      const prevNode = navHistory.length ? findNode(roots, navHistory[navHistory.length - 1]) : null;
      if (prevNode || parentNode || lastQuery) {
        const backBar = el("div", "reader-nav-bar");
        if (prevNode) {
          const backBtn = button("← 返回", () => {
            const prevId = navHistory.pop();
            const target = prevId ? findNode(roots, prevId) : null;
            if (target) void select(target, { fromHistory: true, keepExpanded: true });
          }, "soft");
          backBtn.title = `返回：${prevNode.title}`;
          backBtn.setAttribute("aria-label", `返回 ${prevNode.title}`);
          backBar.append(backBtn);
        }
        if (parentNode && (!prevNode || prevNode.id !== parentNode.id)) {
          const upBtn = button(prevNode ? "↑ 上一级" : "← 返回上一级", () => {
            void select(parentNode, { keepExpanded: true });
          }, "soft");
          upBtn.title = `上一级：${parentNode.title}`;
          upBtn.setAttribute("aria-label", `返回上一级 ${parentNode.title}`);
          backBar.append(upBtn);
        }
        if (lastQuery) {
          backBar.append(
            button(`← 返回搜索结果 (${lastQuery.hits.length})`, () => renderQueryPanel(), "soft"),
          );
        }
        aside.append(backBar);
      }
      if (ancestors.length) {
        const crumb = el("nav", "reader-breadcrumb");
        crumb.setAttribute("aria-label", "层级路径");
        ancestors.forEach((ancestor, idx) => {
          if (idx > 0) crumb.append(el("span", "reader-crumb-sep", "›"));
          const crumbBtn = button(ancestor.title, () => {
            void select(ancestor, { keepExpanded: true });
          }, "reader-crumb");
          crumbBtn.title = `跳转到：${ancestor.title}`;
          crumb.append(crumbBtn);
        });
        aside.append(crumb);
      }
      if (node.children) {
        if (keepExpanded) {
          expanded.add(node.id);
        } else {
          expanded.has(node.id)
            ? expanded.delete(node.id)
            : expanded.add(node.id);
        }
        aside.append(
          el(
            "span",
            "detail-meta",
            `${node.children.length} 项 · 显式使用 ${node.uses}`,
          ),
        );
        const branchTools = el("div", "branch-tools");
        branchTools.append(
          button('仅看本区', () => {
            only = new Set(subtreeIds(findNode(roots,node.id) || node));
            expanded.add(node.id);
            queryMode = false; query = ''; search.value = ''; hits = [];
            paint();
          }, 'soft'),
          button(
            "展开本区",
            () => {
              const open = (n) => {
                if (n.children) {
                  expanded.add(n.id);
                  n.children.forEach(open);
                }
              };
              queryMode = false;
              query = "";
              search.value = "";
              open(findNode(roots, node.id) || node);
              paint();
            },
            "soft",
          ),
          button(
            "收起本区",
            () => {
              const fold = (n) => {
                expanded.delete(n.id);
                n.children?.forEach(fold);
              };
              queryMode = false;
              query = "";
              search.value = "";
              fold(findNode(roots, node.id) || node);
              paint();
            },
            "soft",
          ),
        );
        aside.append(branchTools);
        for (const child of node.children)
          aside.append(
            button(child.title, () => select(child, { keepExpanded: true }), "knowledge-child"),
          );
      } else {
        aside.append(
          el(
            "div",
            "detail-meta",
            [
              node.pending
                ? "待审核"
                : node.type === "skill"
                  ? "Skill"
                  : {
                      profile: "画像",
                      project: "项目",
                      goal: "目标",
                      discuss: "讨论",
                      team: "团队",
                      mail: "交接",
                    }[node.type] ||
                    node.review?.label ||
                    "Wiki",
              `显式使用 ${node.uses}`,
            ].join(" · "),
          ),
          el("code", "detail-path", node.path),
        );
        if (node.tags?.length)
          aside.append(el("div", "detail-meta", node.tags.join(" · ")));
        const body = el("article", "knowledge-body markdown-body", "正在读取文档…");
        body.setAttribute('aria-busy','true');
        article = body;
        if (node.url) {
          const link = el('a', 'detail-meta', '来源 ↗');
          link.href = node.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; aside.append(link);
        }
        for (const [url, label] of [[node.evidence_url, '证据 ↗'], [node.approval_url, '审核 ↗']]) {
          if (!url) continue;
          const link = el('a', 'detail-meta', label); link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer'; aside.append(link);
        }
        if (node.pending && node.type !== 'team') {
          aside.append(
            button(
              "审核",
              () => {
                if (actions.canLeave?.() === false) return;
                if (!reviewDialog) {
                  reviewDialog = el("dialog", "draft-discussion learning-draft-review");
                  reviewDialog.setAttribute("aria-label", "草稿审阅");
                  const pane = el("section", "draft-reader");
                  reviewDialog.append(pane);
                  shell.append(reviewDialog);
                  const closeReview = () => {
                    if (actions.canLeave?.() === false) return;
                    reviewReader.close();
                    reviewDialog.close();
                  };
                  reviewDialog.oncancel = event => {
                    event.preventDefault();
                    closeReview();
                  };
                  reviewReader = createDraftReader({
                    dom, state, actions, api,
                    onClose: closeReview,
                    onChange: () => void refresh(),
                  });
                }
                reviewDialog.showModal();
                void reviewReader.open(reviewDialog.firstElementChild, node.path);
              },
              "soft",
            ),
          );
        }
        aside.append(body);
        if (['goal','discuss'].includes(node.type)) {
          const flow = el('details','knowledge-workflow');
          const content = el('div');
          flow.append(el('summary',null,'流程与执行'),content);
          let loaded = false;
          flow.ontoggle = () => {
            if (!flow.open || loaded) return;
            loaded = true;
            showWorkflow(content,node,{el,button,api,active:()=>current===ticket && selected===node.id});
          };
          body.before(flow);
        }
        if (node.metadata || node.governance) {
          const attrs = el("details", "node-attributes");
          attrs.append(el("summary", null, "属性"));
          for (const [key, value] of Object.entries(
            node.metadata || node.governance,
          )) {
            const row = el("div", "attribute-row");
            row.append(el("span", null, key), el("span", null, String(value)));
            attrs.append(row);
          }
          aside.append(attrs);
        }
        if (current !== ticket) return;
        const pointById = new Map();
        for (const domain of map.domains || []) {
          for (const cluster of domain.clusters || []) {
            for (const point of cluster.points || []) pointById.set(point.id, point);
          }
        }
        const findInRoots = (targetId) => {
          const walk = (items) => {
            for (const item of items) {
              if (item.id === targetId) return item;
              const found = item.children && walk(item.children);
              if (found) return found;
            }
          };
          return walk(roots);
        };
        const related = (node.relations || []).filter((item) => item.resolved);
        if (related.length) {
          aside.append(el("div", "detail-meta", `关联 (${related.length})`));
          for (const relation of related) {
            const other = pointById.get(relation.target_id);
            if (other)
              aside.append(
                button(
                  other.title,
                  () => {
                    const target = findInRoots(other.id);
                    if (target) void select(target);
                  },
                  "knowledge-child",
                ),
              );
          }
        }
        const outgoingIds = new Set(related.map((item) => item.target_id));
        const seenBack = new Set();
        const backlinks = [];
        const addBacklink = (sourceId, relationLabel) => {
          if (!sourceId || sourceId === node.id || outgoingIds.has(sourceId) || seenBack.has(sourceId)) return;
          const sourcePoint = pointById.get(sourceId);
          if (!sourcePoint) return;
          seenBack.add(sourceId);
          backlinks.push({ point: sourcePoint, relation: relationLabel || "引用" });
        };
        for (const candidate of pointById.values()) {
          if (candidate.id === node.id) continue;
          for (const rel of candidate.relations || []) {
            if (rel.resolved && rel.target_id === node.id) {
              addBacklink(candidate.id, rel.type_label || rel.type || rel.kind);
            }
          }
        }
        for (const edge of [...(map.edges || []), ...(contexts?.edges || [])]) {
          for (const claim of edge.claims || []) {
            if (claim.to === node.id) {
              addBacklink(claim.from, edge.type_label || edge.type || claim.raw_type);
            }
          }
          if (edge.to === node.id && edge.from) {
            addBacklink(edge.from, edge.relation || edge.type_label || edge.kind || edge.type);
          }
        }
        if (backlinks.length) {
          aside.append(el("div", "detail-meta", `反向关联 (${backlinks.length})`));
          for (const item of backlinks) {
            const backBtn = button(
              item.point.title,
              () => {
                const target = findInRoots(item.point.id);
                if (target) void select(target);
              },
              "knowledge-child",
            );
            backBtn.append(el("small", "detail-meta", item.relation));
            aside.append(backBtn);
          }
        }
      }
      paint();
      if (!article) return;
      try {
        const file = await api.request(documentRoute(node));
        if (current !== ticket || sequence !== readSequence || selected !== node.id) return;
        if (node.type === 'team' && file.revision !== node.revision)
          throw Error('团队资料版本不一致，请重新选择');
        if (typeof file.body_html !== 'string') throw Error('文档未返回可阅读的正文');
        article.innerHTML = file.body_html;
        const first = article.firstElementChild;
        if (first && /^H[1-6]$/.test(first.tagName) && first.textContent.trim() === node.title.trim()) first.remove();
        if (typeof article.querySelectorAll === 'function') {
          const headings = [...article.querySelectorAll('h2, h3')].filter(
            (item) => (item.textContent || '').trim().length > 0,
          );
          if (headings.length >= 3) {
            const toc = el('details', 'reader-toc');
            toc.open = headings.length <= 8;
            toc.append(el('summary', null, `目录 (${headings.length})`));
            const tocList = el('div', 'reader-toc-list');
            for (const item of headings) {
              tocList.append(
                button(
                  (item.tagName === 'H3' ? '· ' : '') + item.textContent.trim(),
                  () => item.scrollIntoView?.({ behavior: 'smooth', block: 'start' }),
                  item.tagName === 'H3' ? 'reader-toc-item sub' : 'reader-toc-item',
                ),
              );
            }
            toc.append(tocList);
            article.before(toc);
          }
        }
      } catch (error) {
        if (current !== ticket || sequence !== readSequence || selected !== node.id) return;
        article.replaceChildren(el('p',null,'这份文档暂时无法打开。'),button('重试',()=>void select(node),'soft'));
        actions.status(error.message);
      } finally {
        if (current === ticket && sequence === readSequence && selected === node.id) article.removeAttribute('aria-busy');
      }
    }
    search.oninput = () => {
      querySequence++;
      query = search.value;
      queryMode = false;
      hits = [];
      lastQuery = null;
      info.textContent = "";
      paint();
    };
    search.onkeydown = (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        void runQuery();
      }
    };
    function renderQueryPanel() {
      if (!lastQuery) return;
      queryMode = true;
      query = lastQuery.text;
      const { text, elapsed, result } = lastQuery;
      const queryHits = lastQuery.hits;
      selected = null;
      aside.hidden = false;
      shell.classList.add("with-detail");
      aside.replaceChildren();
      aside.scrollTop = 0;
      const header = el("header");
      const close = button("×", () => {
        aside.hidden = true;
        shell.classList.remove("with-detail", "wide-detail");
        wideDetail = false;
      });
      close.setAttribute("aria-label", "关闭详情");
      header.append(el("h2", null, text), close);
      aside.append(header);
      const diag = result.diagnostics || {};
      const backend = diag.actual_backends?.join(", ") || "未报告";
      info.textContent = diag.abstained
        ? `${elapsed} ms · 已拒答`
        : `${elapsed} ms · ${queryHits.length} 命中`;
      aside.append(
        el("div", "detail-meta", `${backend} · ${elapsed} ms（请求往返）`),
      );
      if (diag.abstained) {
        const banner = el("div", "query-abstention");
        const topScore = diag.score_summary?.top_score;
        banner.append(
          el("strong", null, `已拒答：全部候选低于阈值 min_score=${diag.min_score}`),
          el(
            "span",
            null,
            topScore !== undefined
              ? `最高候选分 ${Number(topScore).toFixed(2)}；可在「参数」页调整 recall_min_score。`
              : "未检索到足够相关的页面。",
          ),
        );
        aside.append(banner);
      }
      if (diag.call_trace) aside.append(callTimeline(dom, diag.call_trace));
      for (const hit of queryHits) {
        const row = button(
          "",
          () => {
            const target = findNode(roots, hit.nodeId);
            if (target) void select(target);
          },
          "knowledge-child query-hit-card",
        );
        row.disabled = !hit.nodeId;
        row.title = hit.nodeId || "不在当前图谱中";
        row.append(el("strong", null, hit.title || hit.slug || "未命名"));
        const relScore = Number(hit.relevance ?? hit.score);
        row.append(
          el(
            "small",
            "detail-meta",
            `${hit.domain ? hit.domain + " · " : ""}相关性 ${Number.isFinite(relScore) ? relScore.toFixed(3) : "—"}${hit.nodeId ? "" : " · 图谱未收录"}`,
          ),
        );
        if (hit.body_preview) {
          row.append(el("p", "hit-snippet", hit.body_preview));
        }
        if (Array.isArray(hit.reasons) && hit.reasons.length) {
          row.append(el("small", "hit-reasons", hit.reasons.slice(0, 3).join(" · ")));
        } else if (hit.score_components) {
          const sc = hit.score_components;
          const nodeLabel = typeof sc.node === "string"
            ? sc.node
            : sc.node?.heading || sc.node?.title || (Number.isInteger(sc.node?.index) ? `节点 #${sc.node.index + 1}` : "");
          const chips = [
            nodeLabel ? `命中：${nodeLabel}` : "",
            sc.injection_boost > 1 ? `加权 ×${sc.injection_boost}` : "",
          ].filter(Boolean);
          if (chips.length) row.append(el("small", "hit-reasons", chips.join(" · ")));
        }
        aside.append(row);
      }
      const diagnostics = el("details", "node-attributes");
      diagnostics.append(
        el("summary", null, "诊断"),
        el("pre", null, JSON.stringify(diag, null, 2)),
      );
      aside.append(diagnostics);
      paint();
    }
    async function runQuery() {
      const text = search.value.trim();
      if (!text) return;
      const sequence = ++querySequence,
        start = performance.now();
      run.disabled = true;
      info.textContent = "查询中…";
      try {
        const result = await api.request("/api/workspace/query", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ query: text }),
        });
        if (current !== ticket || sequence !== querySequence) return;
        hits = mapQueryHits(roots, [...(result.knowledge || []), ...(result.team_knowledge || [])]);
        queryMode = true;
        for (const hit of hits)
          if (hit.nodeId) revealNode(roots, hit.nodeId, expanded);
        const elapsed = Math.round(performance.now() - start);
        lastQuery = { text, elapsed, result, hits };
        renderQueryPanel();
      } catch (error) {
        if (current === ticket) {
          info.textContent = "查询失败";
          actions.status(error.message);
        }
      } finally {
        if (current === ticket) run.disabled = false;
      }
    }
    function findByPathOrSlug(targetPath) {
      if (!targetPath) return null;
      const clean = String(targetPath).replace(/^oks:\/\//, "").replace(/\\/g, "/");
      const stem = clean.split("/").pop()?.replace(/\.md$/i, "");
      const walk = (items) => {
        for (const item of items) {
          if (!item.children) {
            const p = (item.path || "").replace(/\\/g, "/");
            const pStem = p.split("/").pop()?.replace(/\.md$/i, "");
            if (p === clean || p.endsWith("/" + clean) || (stem && pStem === stem) || item.id === clean) {
              return item;
            }
          } else {
            const found = walk(item.children);
            if (found) return found;
          }
        }
        return null;
      };
      return walk(roots);
    }
    async function refresh() {
      try {
        const result = await Promise.all([
          api.request("/api/mail/knowledge-map"),
          api.request("/api/studio/usage"),
          api.request("/api/studio/skills"),
          api.request("/api/studio/contexts"),
          api.request("/api/studio/activity?" + new URLSearchParams({date:state.date})),
        ]);
        if (
          current !== ticket ||
          state.tab !== "learning" ||
          state.learn !== "graph"
        )
          return;
        const next = JSON.stringify(result);
        if (next === signature) return;
        signature = next;
        [map, usage, skills, contexts, activity] = result;
        roots = knowledgeOverview(knowledgeTree(map, usage, skills, contexts));
        if (state.pendingNodePath) {
          const pendingTarget = findByPathOrSlug(state.pendingNodePath);
          state.pendingNodePath = null;
          if (pendingTarget) {
            await select(pendingTarget);
          } else {
            paint();
          }
        } else {
          paint();
        }
        const warnings = [
          ...(usage.warnings || []),
          ...(skills.warnings || []),
          ...(contexts.warnings || []),
        ];
        if (map.scope?.truncated) warnings.push("图谱已达读取上限");
        if (warnings.length) actions.status(warnings.join("；"));
      } catch (error) {
        if (current === ticket) actions.status(error.message);
      }
    }
    openNodeFn = async (targetPath) => {
      if (current !== ticket) return;
      const target = findByPathOrSlug(targetPath);
      if (target) {
        state.pendingNodePath = null;
        await select(target);
      } else {
        state.pendingNodePath = targetPath;
        await refresh();
      }
    };
    await refresh();
    if (current === ticket)
      timer = setInterval(() => {
        if (!document.hidden) void refresh();
      }, 10000);
  }
  let openNodeFn = null;
  return {
    render,
    openByPath: (targetPath) => openNodeFn?.(targetPath),
    destroy,
  };
}
