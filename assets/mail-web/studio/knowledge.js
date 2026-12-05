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
    reviewDialog = null;
  function destroy() {
    reviewReader?.close();
    reviewDialog?.remove();
    reviewReader = reviewDialog = null;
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
    const run = button("召回测试", runQuery, "soft");
    run.title = "执行已入库 Wiki 召回测试（待审草稿与讨论不参与正式召回）；耗时包含请求往返";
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
      const viewExpanded = visibleState !== 'all'
        ? new Set([...expanded, ...filtered.flatMap(subtreeIds)])
        : expanded;
      const projection = queryMode && hits.length
        ? projectQuery(filtered, hits, relations)
        : projectKnowledge(filtered, viewExpanded, depth, query, relations);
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
    function resolveRefNode(rawRef) {
      const clean = String(rawRef || "").split("#")[0].trim().replace(/^oks:\/\//, "");
      if (!clean) return null;
      const leaves = [];
      const collect = (items) => items.forEach((n) => (n.children ? collect(n.children) : leaves.push(n)));
      collect(roots);
      const exact = leaves.find((n) => n.id === clean || n.path === clean || n.path === clean + ".md");
      if (exact) return exact;
      const bySlug = leaves.filter((n) => n.path?.split("/").pop().replace(/\.md$/, "") === clean.replace(/\.md$/, ""));
      return new Set(bySlug.map((n) => n.path || n.id)).size === 1 ? bySlug[0] : null;
    }
    async function select(node) {
      if (current !== ticket) return;
      const sequence = ++readSequence;
      let article = null;
      revealNode(roots, node.id, expanded);
      selected = node.id;
      aside.hidden = false;
      shell.classList.add("with-detail");
      aside.replaceChildren();
      const heading = el("header"),
        close = button("×", () => {
          readSequence++;
          selected = null;
          aside.hidden = true;
          shell.classList.remove("with-detail");
          paint();
        });
      close.setAttribute("aria-label", "关闭详情");
      heading.append(el("h2", null, node.title), close);
      aside.append(heading);
      if (node.children) {
        expanded.has(node.id)
          ? expanded.delete(node.id)
          : expanded.add(node.id);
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
            button(child.title, () => select(child), "knowledge-child"),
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
        body.onclick = (event) => {
          const refEl = event.target?.closest?.(".md-ref");
          const codeEl = !refEl ? event.target?.closest?.("code") : null;
          const raw = refEl
            ? (refEl.getAttribute?.("title") || refEl.title || refEl.textContent)
            : (codeEl && /^(?:wiki|drafts|raw|profiles|goal|discuss|mail|skills?)\/\S+$/.test(codeEl.textContent || "")
              ? codeEl.textContent
              : "");
          if (!raw) return;
          const target = resolveRefNode(raw);
          if (target) {
            event.preventDefault?.();
            void select(target);
          }
        };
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
        const relatedTargets = [];
        const seenTargets = new Set([node.id]);
        for (const relation of (node.relations || []).filter((item) => item.resolved)) {
          const other = map.domains
            .flatMap((d) => d.clusters.flatMap((c) => c.points))
            .find((p) => p.id === relation.target_id);
          const target = other && findNode(roots, other.id);
          if (target && !seenTargets.has(target.id)) {
            seenTargets.add(target.id);
            relatedTargets.push(target);
          }
        }
        for (const edge of contexts?.edges || []) {
          const otherKey = edge.a === node.id || edge.a === node.path
            ? edge.b
            : (edge.b === node.id || edge.b === node.path ? edge.a : null);
          const target = otherKey && (findNode(roots, otherKey) || resolveRefNode(otherKey));
          if (target && !target.children && !seenTargets.has(target.id)) {
            seenTargets.add(target.id);
            relatedTargets.push(target);
          }
        }
        if (relatedTargets.length) {
          aside.append(el("div", "detail-meta", "关联"));
          for (const target of relatedTargets) {
            aside.append(
              button(
                target.title,
                () => void select(target),
                "knowledge-child",
              ),
            );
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
      info.textContent = "";
      paint();
    };
    search.onkeydown = (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        void runQuery();
      }
    };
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
        selected = null;
        aside.hidden = false;
        shell.classList.add("with-detail");
        aside.replaceChildren();
        const header = el("header");
        const close = button("×", () => {
          aside.hidden = true;
          shell.classList.remove("with-detail");
        });
        close.setAttribute("aria-label", "关闭详情");
        header.append(el("h2", null, text), close);
        aside.append(header);
        const elapsed = Math.round(performance.now() - start);
        info.textContent = hits.length
          ? `${elapsed} ms · ${hits.length} 篇 Wiki 命中`
          : `${elapsed} ms · 0 篇已入库 Wiki 命中（草稿与讨论未入库）`;
        const backend =
          result.diagnostics?.actual_backends?.join(", ") || "未报告";
        aside.append(
          el("div", "detail-meta", `${backend} · ${elapsed} ms（请求往返）`),
        );
        if (result.diagnostics?.call_trace) aside.append(callTimeline(dom, result.diagnostics.call_trace));
        for (const hit of hits) {
          const row = button(
            hit.title || hit.slug,
            () => {
              const target = findNode(roots, hit.nodeId);
              if (target) void select(target);
            },
            "knowledge-child",
          );
          row.disabled = !hit.nodeId;
          row.title = hit.nodeId || "不在当前图谱中";
          row.append(
            el(
              "small",
              "detail-meta",
              `相关性 ${Number.isFinite(hit.relevance ?? hit.score) ? Number(hit.relevance ?? hit.score).toFixed(3) : "—"}${hit.nodeId ? "" : " · 图谱未收录"}`,
            ),
          );
          aside.append(row);
        }
        const diagnostics = el("details", "node-attributes");
        diagnostics.append(
          el("summary", null, "诊断"),
          el("pre", null, JSON.stringify(result.diagnostics || {}, null, 2)),
        );
        aside.append(diagnostics);
        paint();
      } catch (error) {
        if (current === ticket) {
          info.textContent = "查询失败";
          actions.status(error.message);
        }
      } finally {
        if (current === ticket) run.disabled = false;
      }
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
        paint();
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
    await refresh();
    if (current === ticket)
      timer = setInterval(() => {
        if (!document.hidden) void refresh();
      }, 10000);
  }
  return { render, destroy };
}
