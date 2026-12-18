(function(){
  const root=document.getElementById('run'); if(!root) return; const id=root.dataset.run;
  const el=(t,c,txt)=>{const e=document.createElement(t); if(c) e.className=c; if(txt!==undefined) e.textContent=txt; return e;};
  async function tick(){
    let r; try{ r=await fetch('/api/runs/'+id,{credentials:'same-origin'}); }catch(e){ setTimeout(tick,3000); return; }
    if(!r.ok){ setTimeout(tick,5000); return; }
    const d=await r.json();
    const st=document.getElementById('status'); st.textContent=d.status; st.className='pill '+d.status;
    document.getElementById('usage').textContent=` · ${d.usage.llm_calls} LLM calls · ${d.usage.tokens_in+d.usage.tokens_out} tokens`;
    const plan=document.getElementById('plan'); plan.replaceChildren();
    (d.plan||[]).forEach(s=>plan.appendChild(el('li','',`${s.id} ${s.key} [${s.status}] ${s.need} — queries tried: ${(s.tried||[]).join(' | ')} (${s.origin})`)));
    const tr=document.getElementById('trace'); tr.replaceChildren();
    (d.trace||[]).forEach(t=>{const li=el('li'); li.appendChild(el('span','node',t.node+': ')); li.appendChild(document.createTextNode(t.msg)); tr.appendChild(li);});
    const g=document.getElementById('guards'); g.replaceChildren();
    (d.guard_events||[]).forEach(e=>g.appendChild(el('li','',`${e.layer} · ${e.rule} · ${e.decision}`)));
    if(!(d.guard_events||[]).length) g.appendChild(el('li','muted','none'));
    if(d.report_html){ document.getElementById('report').innerHTML=d.report_html; }  // server-escaped (web/render.py)
    else if(['done','blocked','error'].includes(d.status)) document.getElementById('report').textContent='No letter for this run (see summary).';
    document.getElementById('summary').textContent=d.summary||'';
    const v=d.verification||{}; if(v.n_claims!==undefined && v.n_claims!==null)
      document.getElementById('verification').textContent=`Verifier: ${v.supported}/${v.n_claims} claims supported (support rate ${v.support_rate}); required evidence covered ${Object.values(v.coverage||{}).filter(Boolean).length}/${Object.keys(v.coverage||{}).length}; decision: ${v.decision}`;
    const ab=document.getElementById('approval-box'); ab.replaceChildren();
    (d.approvals||[]).forEach(a=>ab.appendChild(el('p','flash '+(a.status==='pending'?'notice':''),
      `Action ${a.idx}: ${a.type} → ${[].concat(a.target||[]).join(', ')} — ${a.status}${a.decided_by?' by '+a.decided_by:''}${a.status==='pending'?' (waiting for your approval on the Approvals page)':''}`)));
    if(['queued','running','awaiting_approval'].includes(d.status)) setTimeout(tick,2000);
  }
  tick();
})();
