import { callTimeline } from "./call-trace.js";
import { createDraftReader } from "./draft-reader.js";
// Existing oks:// mounts, measured on the server; no fabricated flame spans.
export function createFilesView({ dom, state, actions, api }) {
  const { $, el, button } = dom;
  let ticket = 0, uri = 'oks://', operation = 'ls', limit = 20000, offset = 0;
  let reviewReader = null, reviewDialog = null;
  function destroy() {
    reviewReader?.close();
    reviewDialog?.remove();
    reviewReader = reviewDialog = null;
    ticket++;
  }
  async function render() {
    const current = ++ticket;
    let serial = 0;
    const host = el('div', 'file-workspace'), browser = el('section', 'file-browser'), detail = el('aside', 'call-detail');
    const tools = el('div', 'file-tools'), address = el('input'), body = el('div');
    address.value = uri; address.setAttribute('aria-label', '虚拟路径');
    const budget = el('input'); budget.type = 'number'; budget.min = 1; budget.max = 200000; budget.value = limit;
    budget.setAttribute('aria-label', '读取字符上限'); budget.title = '字符上限';
    budget.onchange = () => { limit = Math.max(1, Math.min(200000, Number(budget.value) || 20000)); if (operation !== 'ls') void load('read'); };
    tools.append(button('↑', () => {
      const next = uri.replace(/\/$/, '').split('/'); next.pop();
      uri = next.length > 2 ? next.join('/') + '/' : 'oks://'; offset = 0; void load('ls');
    }), address, budget, button('打开', open));
    address.onkeydown = e => { if (e.key === 'Enter') void open(); };
    browser.append(tools, body); host.append(browser, detail); $('content').append(host);
    function trace(record) {
      detail.replaceChildren(el('strong', null, '读取状态'), el('div', 'detail-meta', record.uri));
      if (/^oks:\/\/drafts\/.+\.md$/.test(record.uri || '')) {
        const draftRel = record.uri.slice(6);
        detail.append(button('审阅草稿', () => {
          if (actions.canLeave?.() === false) return;
          if (!reviewDialog) {
            reviewDialog = el('dialog', 'draft-discussion learning-draft-review');
            reviewDialog.setAttribute('aria-label', '草稿审阅');
            const pane = el('section', 'draft-reader');
            reviewDialog.append(pane);
            host.append(reviewDialog);
            const closeReview = () => {
              if (actions.canLeave?.() === false) return;
              reviewReader.close();
              reviewDialog.close();
            };
            reviewDialog.oncancel = (event) => {
              event.preventDefault();
              closeReview();
            };
            reviewReader = createDraftReader({
              dom, state, actions, api,
              onClose: closeReview,
              onChange: () => void load(operation),
            });
          }
          reviewDialog.showModal();
          void reviewReader.open(reviewDialog.firstElementChild, draftRel);
        }, 'soft'));
      }
      const diag = el('details');
      diag.append(
        el('summary', null, `底层诊断 · ${record.operation} (${record.total_ms.toFixed(1)} ms)`),
        el('small', 'detail-meta', `${record.status} · ${record.output_bytes ?? '—'} B`),
        callTimeline(dom, record),
        el('pre', null, JSON.stringify(record, null, 2)),
      );
      detail.append(diag);
      if (record.comparison) detail.append(el('div', 'detail-meta', record.comparison.equivalent ? `输出一致 · VFS ${record.comparison.vfs_ms.toFixed(3)} / 直接 ${record.comparison.direct_ms.toFixed(3)} ms · 单次顺序测量` : '输出不一致'));
    }
    async function open() {
      uri = address.value; offset = 0; const requested = uri;
      try {
        const data = await api.request('/api/studio/fs?' + new URLSearchParams({uri, operation:'stat'}));
        if (current === ticket && requested === uri) await load(data.result.type === 'directory' ? 'ls' : 'read');
      } catch(error) { actions.status(error.message); }
    }
    async function history(requestNo) {
      const data = await api.request('/api/studio/fs-history');
      if (current !== ticket || requestNo !== serial) return;
      const list = el('div', 'call-history'); list.append(el('strong', null, '历史'));
      for (const record of data.records.filter(r => new Date(r.at).toLocaleDateString('sv-SE') === state.date).slice(-12).reverse())
        list.append(button(`${record.operation} · ${record.total_ms.toFixed(2)} ms · ${record.uri}`, () => trace(record), 'file-entry'));
      detail.append(list);
    }
    async function load(nextOperation) {
      const requestNo = ++serial;
      operation = nextOperation;
      const requested = uri;
      address.value = uri;
      try {
        const data = await api.request('/api/studio/fs?' + new URLSearchParams({ uri, operation, limit, offset }));
        if (current !== ticket || requested !== uri || requestNo !== serial) return;
        body.replaceChildren();
        const result = data.result;
        if (result.entries) {
          for (const item of result.entries) body.append(button((item.type === 'directory' ? '▸ ' : '') + item.name, () => {
            uri = item.uri; offset = 0; void load(item.type === 'directory' ? 'ls' : 'read');
          }, 'file-entry'));
        } else if (typeof result.content === 'string') {
          body.append(button('同文件对比', () => load('compare'), 'soft'), el('pre', null, result.content));
          if (result.truncated) body.append(el('small', 'detail-meta', `${result.offset}–${result.offset + result.returned_chars} / ${result.total_chars} 字符`), button('下一段', () => {offset = result.next_offset; void load('read');}, 'soft'));
        } else body.append(el('pre', null, JSON.stringify(result, null, 2)));
        trace(data.trace); await history(requestNo);
      } catch (error) { if (current === ticket && requestNo === serial) { actions.status(error.message); await history(requestNo); } }
    }
    await load(operation);
  }
  return { render, destroy };
}
