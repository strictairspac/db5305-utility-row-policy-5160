import {heading, panel} from '../components/common/heading.js';
import {entries, records} from '../components/common/records.js';
import {topic} from '../constants/project.js';
import {date, el, esc} from '../utils/dom.js';
import {submit} from '../hooks/submit.js';

const replicaLabels = {
  confirmed: {tone:'complete', text:'已在副本确认'},
  pending: {tone:'pending', text:'暂时无法确认'},
  absent: {tone:'failed', text:'确认没有该证据'},
  unsigned: {tone:'pending', text:'已入库但未签署'},
  mismatch: {tone:'failed', text:'与签署不一致'},
  inconsistent: {tone:'failed', text:'台账不一致'},
  invalid_receipt: {tone:'failed', text:'回执无效'},
  unavailable: {tone:'failed', text:'副本不可用'},
};

function replicaResult(result) {
  const label = replicaLabels[result.state] || {tone:'pending', text:result.state};
  const detail = result.detail ? `<pre>${esc(result.detail)}</pre>` : '';
  const evidence = result.evidence
    ? `<p class="note">证据 #${esc(result.evidence.id)} · 校验码 <code class="digest">${esc(result.evidence.digest)}</code></p>`
    : '';
  const retry = result.retryable ? '<p class="note">稍后重试即可；这期间不会把已签署的证据判成未签署。</p>' : '';
  return `<div class="replica-result" data-testid="replica-state" data-state="${esc(result.state)}">
    <p><span class="status" data-state="${esc(label.tone)}">${esc(label.text)}</span> ${esc(result.message)}</p>${evidence}${retry}${detail}</div>`;
}

export function evidencePage(state, identity) {
  const current = state.evidence.find(row=>row.id===identity) || state.evidence[0];
  if (!current) return heading(topic.modules[3]) + '<p class="empty">执行完成后，可查看、复核和导出证据。</p>';
  const {report} = current;
  const metrics = Object.entries(report.metrics).map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('');
  const sections = report.sections.map(x=>panel(x.title, entries(x.rows))).join('');
  const review = current.reviewer ? `<p data-testid="reviewed">${esc(current.reviewer)} · ${esc(date(current.reviewed_at))}</p><p>${esc(current.review_note)}</p>`
    : state.session.role==='reviewer'?'<form id="review-form"><label>复核意见<textarea name="note" maxlength="500" required></textarea></label><button>签署复核</button></form>'
    : '<p class="note">待复核员签署</p>';
  const receipt = current.reviewer
    ? `<div class="receipt"><p class="note">签署入库后可凭回执在只读副本查阅，副本落后时只会回答「暂时无法确认」。</p><button class="secondary" type="button" id="receipt">取回执并在副本查阅</button><pre id="receipt-token" hidden></pre></div>`
    : '';
  const history = state.evidence.map(row=>[`<a href="#evidence/${row.id}">执行 ${row.run_id}</a>`, esc(row.report.summary), esc(row.reviewer || '待复核')]);
  return `${heading(topic.modules[3], report.summary, `<button id="download" data-id="${current.id}">导出证据</button>`)}
    <div class="spread evidence-top"><dl class="metrics">${metrics}</dl><aside class="brief"><h2>复核签署</h2>${review}${receipt}<details><summary>结果校验码</summary><code class="digest">${esc(current.digest)}</code></details></aside></div>
    <section id="replica-panel" class="panel" hidden></section>
    ${sections}<details><summary>历史证据</summary>${records(['执行','结论','复核'], history)}</details>`;
}

export function bindEvidence(api, update, fail) {
  const button = document.getElementById('download');
  if (!button) return;
  const identity = button.dataset.id;
  button.addEventListener('click', async()=>{
    try {
      const response = await api(`/evidence/${identity}/download`, {response:true});
      const url = URL.createObjectURL(await response.blob());
      const link = el('a');
      link.href = url;
      link.download = `evidence-${identity}.json`;
      link.click();
      setTimeout(()=>URL.revokeObjectURL(url), 1000);
    } catch (error) { fail(error); }
  });
  document.getElementById('receipt')?.addEventListener('click', async()=>{
    const panel = document.getElementById('replica-panel');
    const token = document.getElementById('receipt-token');
    panel.hidden = false;
    panel.innerHTML = '<h2>只读副本查阅</h2><p class="note">正在取回执并查阅副本…</p>';
    try {
      const issued = await api(`/evidence/${identity}/receipt`);
      token.hidden = false;
      token.textContent = issued.receipt;
      const result = await api(`/replica/evidence/${identity}`, {receipt:issued.receipt});
      panel.innerHTML = `<h2>只读副本查阅</h2>${replicaResult(result)}`;
    } catch (error) {
      // A 503 (pending) carries a structured body on the error; show it as-is.
      if (error.status === 503 && error.body) panel.innerHTML = `<h2>只读副本查阅</h2>${replicaResult(error.body)}`;
      else { panel.innerHTML = '<h2>只读副本查阅</h2><p class="error">'+esc(error.message)+'</p>'; }
    }
  });
  submit('review-form', async data=>{
    await api(`/evidence/${identity}/review`, {method:'POST', data:{note:data.get('note')}});
    await update();
  }, fail);
}
