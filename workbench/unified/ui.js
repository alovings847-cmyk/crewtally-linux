'use strict';
const $ = (selector, parent = document) => parent.querySelector(selector);
const main = $('#content'), dialog = $('#dialog'), mobile = matchMedia('(max-width: 680px)');
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const glyph = {
  home:'<path d="M3 10 10 4l7 6v7h-5v-5H8v5H3Z"/>',
  inbox:'<path d="M3 5h14l2 11H1L3 5Z"/><path d="M2 11h4l2 2h4l2-2h4"/>',
  folder:'<path d="M2 6h6l2 2h8v9H2Z"/><path d="M2 6V4h5l3 3"/>',
  check:'<path d="M4 10l4 4 8-8"/>',
  file:'<path d="M5 2h7l4 4v12H5Z"/><path d="M12 2v5h4M8 10h5m-5 4h5"/>',
  trail:'<path d="M2 14h4V7h4v6h4V4h4"/><circle cx="18" cy="4" r="1"/>',
  settings:'<circle cx="10" cy="10" r="3"/><path d="M10 1v3m0 12v3M1 10h3m12 0h3M3.6 3.6l2 2m8.8 8.8 2 2m0-12.8-2 2m-8.8 8.8-2 2"/>',
};
const icon = (name) => '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'+glyph[name]+'</svg>';
const labels = {
  judgment:['需人工判断','warn'],copy_scheduled:['附件已预约','live'],copy_paused:['预约已暂停','warn'],copy_blocked:['预约未完成','alert'],
  model_pending:['等待模型初稿','live'],model_failed:['本轮初稿失败','alert'],model_paused:['模型派发已暂停','warn'],
  model_cancelled:['初稿已取消','warn'],budget_blocked:['额度不足','alert'],verify_unconfirmed:['待确认核验结果','alert'],
  accepted:['必交成品已验收','good'],awaiting_review:['等待人工审核','warn'],needs_input:['等待提交','warn'],
  failed:['本轮交付有失败或中断','alert'],blocked:['交付受阻','alert'],verification_only:['仅核验通过','good'],inspection_only:['只读副本','warn'],
  approved:['已通过','good'],review:['等你审核','warn'],legacy_review:['旧版已批 · 待复核','warn'],evidence_pending:['缺少交付证据','alert'],stopped:['待诊断','alert'],diagnosed:['可接手','warn'],archive_expired:['待重新核对','warn'],
  returned:['已退回','alert'],running:['进行中','live'],starting:['即将开始','live'],stopping:['正在停止','warn'],
  ready:['可以开始','live'],draft:['未开工',''],waiting:['等上游通过',''],invalid_receipt:['读取回执不一致','alert'],change:['待确认返工','warn']
};
const tag = (status) => {const [name, cls] = labels[status] ?? [status, '']; return '<span class="tag '+cls+'">'+esc(name)+'</span>';};
const path = (view, pid, id, ref) => '#'+[view,pid,id,ref].filter(Boolean).map(encodeURIComponent).join('/');
const workItems = (p) => p ? p.nodes.flatMap(n => {const slots = (p.slots ?? []).filter(s => s.node === n.id); return slots.length ? slots.map(s=>({...s, title:s.name, exact:true, nodeTitle:n.title})) : [{...n,nodeTitle:n.title,status:n.status==='ready'&&p.status==='draft'?'draft':n.status}];}) : [];
const currentStatus = (p, work) => p.status==='draft'?'draft':work.status;
const shownState = (w,state=w.status) => state==='diagnosed'&&w.archive_grant_expired?'archive_expired':state;
let global = {profile:null,projects:[]}, cache = new Map(), generation = 0, working = false, failure = '', thought = '', flashTimer, menuOpen = false;
let experiencePreview=null;
function route() {
  let parts=[]; try {parts=location.hash.slice(1).split('/').map(decodeURIComponent);} catch {}
  const [kind,pid,id,ref]=parts;
  return {kind:['home','inbox','intake','portfolio','projects','ops','project','stages','links','group','work','settings','memory','background','dispatch','release'].includes(kind)?kind:'home',pid,id,ref};
}
function responseOf(res) {return res.json().then(data=>{if(!res.ok)throw new Error(data.error || '本机请求失败');return data;});}
function sendSupervisorTurn(name,pid,entity,payload,version=null) {
  return fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':global.csrf??''},
    signal:payload?.repeat_of!==undefined&&AbortSignal.timeout?AbortSignal.timeout(5000):undefined,
    body:JSON.stringify({action:name,project_id:pid,entity_id:entity??null,expected_version:version,payload})}).then(responseOf);
}
function get(pid) {
  return fetch('/api/state'+(pid?'?project_id='+encodeURIComponent(pid):''),{
    cache:'no-store',signal:AbortSignal.timeout?.(15000)
  }).then(responseOf);
}
function toast(message) {
  const box=$('#notice');box.textContent=message;box.hidden=false;
  clearTimeout(flashTimer);flashTimer=setTimeout(()=>box.hidden=true,3400);
}
const actionNames = {recheck_archive_slot:'旧授权已作废，请重新核对；尚未派发',set_delivery_audience:'已保存本版交付范围',preview_delivery_export:'清单已核对，确认前不生成包',prepare_global_dispatch:'已校验全局候选 · 尚未派发',adopt_global_dispatch:'已按范围采用；未自动开工或返工',save_workspace_tool_consent:'已保存本机工具权限',save_role_model:'已保存角色模型，尚未测试连通',record_project_experience:'已保存带来源的记忆',revise_project_memory:'新版已保存；旧审批不变',clear_project_memory:'已清除记忆；不会再推荐',set_project_memory_topic:'已按明确的工作类型筛选',adopt_project_experience:'已添加本简报参考，未开工',preview_node_diagnostic:'已核对选中的历史输入',start_node_diagnostic:'已登记隔离诊断，不改变正式交付',save_project_call_budget:'已保存项目模型调用额度',prepare_delivery_export:'已验证当前导出权限',send_workspace_note:'已提交搭档本机收件',create_intake_draft:'草案已建，尚未开工',publish_supervisor_summary:'已保存主管摘要',send_note:'已记录在本机',send_coordinator_note:'已提交搭档本机收件',proposal_from_note:'已生成影响预览；尚未执行',save_profile:'已保存本机搭档',create_project:'已建草稿，尚未开工',add_node:'已添加计划分组',rename_draft_group:'已更新分组名称',remove_draft_group:'已移除计划分组',add_slot:'已加交付项',adopt_plan_candidate:'已采用为新草案，尚未开工',edit_draft_goal:'草案已更新，尚未开工',edit_draft_slot:'交付约定已更新，尚未开工',start_project:'已确认开工',start_slot:'已提交本机运行',start_run:'已提交本机运行',review:'已保存审核结果',review_slot:'已通过当前成果',return_slot:'已保留并退回原稿',revalidate_legacy_slot:'原批准记录已人工复核',redirect_legacy_note:'已重新指定本机收件',resolve_creative_judgment:'已登记人工判断',diagnose:'已登记诊断',diagnose_slot:'已登记诊断',handoff:'已提交接手',handoff_slot:'已提交同版接手',propose_change:'已生成影响预览，未改动旧成果',approve_change:'已批准返工范围'};
async function action(name,pid,entity,version,payload={}) {
  if(working) throw Error('正在处理另一项请求，请稍等');
  working=true; ++generation;
  try {
    const intake=name==='send_workspace_note'||name==='lookup_workspace_note';
    const data=await fetch('/api/action',{
      signal:intake&&AbortSignal.timeout?AbortSignal.timeout(5000):undefined,
      method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':global.csrf??''},
      body:JSON.stringify({action:name,project_id:pid??null,entity_id:entity??null,expected_version:version??null,payload}),
    }).then(responseOf);
    global={...global,profile:data.profile,projects:data.projects,csrf:data.csrf,workspace_intake:data.workspace_intake??global.workspace_intake,partner_model:data.partner_model??global.partner_model,model_routes:data.model_routes??global.model_routes,workspace_tool_consent:data.workspace_tool_consent??global.workspace_tool_consent,workspace_text_consent:data.workspace_text_consent??global.workspace_text_consent,startup_health:data.startup_health??global.startup_health,memory_center:data.memory_center??global.memory_center,requirement_candidates:data.requirement_candidates??global.requirement_candidates,background_jobs:data.background_jobs??global.background_jobs,global_dispatch:data.global_dispatch??global.global_dispatch};
    if(data.project)cache.set(data.project.id,data.project);
    if(data.memory_center){
      const usable=new Set(data.memory_center.filter(w=>w.status==='available').map(w=>w.id));
      for(const [id,p] of cache)cache.set(id,{...p,memory_recommendations:(p.memory_recommendations??[]).filter(w=>usable.has(w.id))});
    }
    const cancelCopy={stopping:'已提交停止，正在确认本机进程退出',cancelled:'已停止本机接收',already_finished:'调用已结束，保留原记录'};
    const submitted=data.workspace_submit?.state;
    if(submitted==='found')toast('已按编号核对：留言已保存，没有重发');
    else if(!submitted||submitted==='saved')toast(name==='cancel_role_call'?cancelCopy[data.cancel_role_result]??'已刷新调用状态':actionNames[name]??'已保存');
    return data;
  } finally {working=false;}
}
function menu(open,restore=false) {
  menuOpen=open&&mobile.matches;
  const rail=$('#rail'),button=$('#mobile-menu');
  rail.classList.toggle('open',menuOpen);rail.inert=mobile.matches&&!menuOpen;
  $('#shade').hidden=!menuOpen;button.setAttribute('aria-expanded',String(menuOpen));
  if(menuOpen) $('.brand',rail).focus(); else if(restore) button.focus();
}
const inspectionActions=new Set(['refresh','drawer-open','drawer-close','inspect-skill','preview-experience',
  'download-project','download-artifact','download-draft','copy-artifact','download-confirmed-release']);
function inspectionControls(container){
  if(!global.startup_health?.restored_inspection_only)return;
  for(const b of container.querySelectorAll('button'))if(!inspectionActions.has(b.dataset.act))b.disabled=true;
  for(const t of container.querySelectorAll('textarea'))t.readOnly=true;
}
// A conversation stays live while the user writes. Keep the actual editing subtree attached:
// recreating a textarea and replaying its value loses the browser's IME composition and undo stack.
function liveEditor() {
  const el=document.activeElement;
  return el?.matches('.talk-composer textarea, #intake-form textarea, #dispatch-form textarea')?el:null;
}
function paintPanel(panel,html) {
  const editor=liveEditor();
  if(!editor || !panel.contains(editor)) {panel.innerHTML=html;return;}
  const view=document.createElement('template');
  view.innerHTML=html;
  const form=editor.form, incoming=view.content.querySelector('#'+form.id);
  const path=[];
  let old=editor, next=incoming?.querySelector('textarea[name="body"]');
  if(incoming?.dataset.project===form.dataset.project && incoming?.dataset.scope===form.dataset.scope) {
    while(old!==panel && next && old.nodeName===next.nodeName){
      path.push([old,next]);
      old=old.parentNode;next=next.parentNode;
    }
  }
  // Navigation to a different conversation must load that conversation's own draft.
  if(old!==panel || next!==view.content){panel.innerHTML=html;return;}
  Object.assign(form.dataset,incoming.dataset);
  for(const [current,replacement] of path){
    for(const side of ['before','after']){
      const siblings=node=>{
        const list=[...node.parentNode.childNodes], index=list.indexOf(node);
        return side==='before'?list.slice(0,index):list.slice(index+1);
      };
      const was=siblings(current), now=siblings(replacement);
      if(was.length===now.length&&was.every((n,i)=>n.isEqualNode(now[i])))continue;
      for(const child of was)child.remove();
      current[side](...now);
    }
  }
}
function setPage(html, title, parents=[]) {
  const back=history.state?.inboxOrigin,r=route();
  if(back&&['work','links'].includes(r.kind)&&[path('inbox'),path('inbox',r.pid)].includes(back))
    parents=[[back,back==='#inbox'?'← 返回待办':'← 返回本项目待办'],...parents];
  const crumb = parents.map(([href,t])=>'<a class="label-trunc" href="'+esc(href)+'">'+esc(t)+'</a><span class="crumb-sep" aria-hidden="true">/</span>').join('');
  $('#breadcrumb').innerHTML=crumb+'<span class="label-trunc">'+esc(title)+'</span>';
  const health=global.startup_health;
  const warning=health?.upgrade_state==='inspection'?
    '<div class="callout" role="status"><strong>版本升级演练 · 安全只读</strong><p>可以核对旧项目、审批和交付。未切换原库，也不会运行旧任务。</p></div>':
    health?.restored_inspection_only?
    '<div class="callout" role="status"><strong>恢复副本 · 安全只读</strong><p>可查项目或下载已审交付；没有恢复模型、派发任务或办理待确认事项。</p></div>':
    (health?.upgrade_state==='activated'?
    '<div class="callout" role="status"><strong>已切换到新版本 · 原库保留</strong><p>需要回退时，先退出新工作台，再用原版本打开原目录。这里新增的工作不会合并回原库。</p></div>':'')+
    (health?.model_dispatch_paused?
    '<div class="callout" role="status"><strong>本机离线模式</strong><p>本机检查照常运行；模型请求保留在队列，不连接任何模型。</p></div>':'');
  paintPanel(main,warning+html);
  inspectionControls(main);
  if(typeof drawerState!=='undefined'&&drawerState)drawDrawer();
  document.title=title+' · 搭档';
}
const heading=(eyebrow,title,sub='',actions='') => '<header class="pagehead"><div class="pagehead-copy"><div class="overline">'+esc(eyebrow)+'</div><h1>'+esc(title)+'</h1>'+(sub?'<p>'+esc(sub)+'</p>':'')+'</div>'+(actions?'<div class="actions">'+actions+'</div>':'')+'</header>';
const button=(name,txt,cls='',x='')=>'<button type="button" class="button '+cls+'" data-act="'+name+'" '+x+'>'+esc(txt)+'</button>';
const emptyNote=(msg)=>'<p class="empty-note">'+esc(msg)+'</p>';
const section=(title,href,link,content)=>'<section><div class="section-top"><h2>'+esc(title)+'</h2>'+(href?'<a class="tiny-link" href="'+href+'">'+esc(link)+' ↗</a>':'')+'</div>'+content+'</section>';
const arrow='<span class="right-arrow" aria-hidden="true">›</span>';
// One entry per work destination, or per required (change, receiving group) judgment.
function decisionItems(p) {
  if(!p)return [];
  const changed=new Set((p.pending_changes??[]).map(c=>c.target));
  const items=[];
  for(const w of workItems(p)){
    const status=changed.has(w.id)?'change':currentStatus(p,w);
    if(['review','legacy_review','stopped','diagnosed','change'].includes(status))
      items.push({href:path('work',p.id,w.id),title:w.title,group:w.nodeTitle,status:shownState(w,status)});
  }
  for(const j of p.board_proof?.automation_jobs??[]){
    if(j.kind!=='creative_judgment'||j.request.required===false||j.result?.status==='resolved_by_human')continue;
    items.push({href:path('links',p.id,j.change_id,j.group_id),title:j.request.decision,
      group:p.nodes.find(n=>n.id===j.group_id)?.title??'跨组衔接',status:'judgment'});
  }
  return items;
}
function decisionLink(p,items) {
  const judgment=items.every(x=>x.status==='judgment');
  return '<a class="ops-group" href="'+path('inbox',p.id)+'">'+items.length+(judgment?' 项需人工判断':' 项等你处理')+' ↗</a>';
}
const deliveryPhase=(p,w)=>p.status==='draft'?'draft':p.delivery_status?.items[w.id]?.state??w.status;
function workRow(p,w) {
  const sub=w.exact?'版本 '+w.version+(w.attempt?' · 第 '+w.attempt+' 次尝试':''):(w.run?'已记录本轮运行':'');
  return linkedRow(path('work',p.id,w.id),w.title,sub,shownState(w,deliveryPhase(p,w)));
}
function linkedRow(href,title,sub,status) {
  const tone=(labels[status]??[])[1]??'';
  return '<a class="row" href="'+href+'"><span class="item-icon '+tone+'">'+icon(tone==='alert'?'trail':tone==='good'?'check':'file')+'</span><span class="row-copy"><span class="row-title">'+esc(title)+'</span><span class="row-sub">'+esc(sub)+'</span></span>'+tag(status)+arrow+'</a>';
}
// Keep full route IDs, but distinguish projects with identical titles in each selector.
function projectLabeler(projects) {
  const names=new Map(), prefixes=new Map();
  for(const x of projects){
    const prefix=x.id.slice(0,8);
    names.set(x.name,(names.get(x.name)??0)+1);
    prefixes.set(prefix,(prefixes.get(prefix)??0)+1);
  }
  return x=>{
    if(names.get(x.name)===1)return x.name;
    const prefix=x.id.slice(0,8);
    return x.name+' · '+(prefixes.get(prefix)===1?prefix:x.id);
  };
}
function railTitle(x,title){
  const suffix=title.slice(x.name.length);
  return '<span class="label-trunc">'+esc(x.name)+'</span>'+(suffix?'<small class="project-id">'+esc(suffix)+'</small>':'');
}
function renderInbox(pid,inbox,count,name) {
  const pending=global.projects.filter(x=>inbox.get(x.id).length);
  const grouped=!pid&&pending.length>1;
  const project=pid?global.projects.find(x=>x.id===pid):pending[0];
  const rows=grouped?pending.map(x=>
    '<a class="row" href="'+path('inbox',x.id)+'"><span class="item-icon">'+icon('folder')+
    '</span><span class="row-copy"><span class="row-title">'+esc(name(x))+'</span></span>'+
    '<span class="tag warn">'+inbox.get(x.id).length+' 项待办</span>'+arrow+'</a>'):
    (inbox.get(project?.id)??[]).map(item=>linkedRow(item.href,item.title,pid?item.group:name(project)+' · '+item.group,item.status));
  const back=pid?'<a class="button" href="#inbox">← 返回全部待办（'+count+'）</a>':'';
  const title=pid?(project?name(project):'未找到项目'):'待我确认';
  const intro=global.startup_health?.restored_inspection_only?'仅供核对，不能在副本中办理。':grouped?pending.length+' 个项目 · 共 '+count+' 项待办':pid?rows.length+' 项待办':'点开事项核对原始记录，再决定怎么处理。';
  setPage(heading(pid?'待我确认':'项目工作室',title,rows.length?intro:'',back)+
    (rows.length?'<div class="project-list">'+rows.join('')+'</div>':emptyNote(pid&&!project?'请返回全部待办。':'暂无待确认事项。')),'待我确认');
}
function render() {
  const r=route(), p=cache.get(r.pid), profile=global.profile;
  const name=projectLabeler(global.projects);
  const inbox=new Map(global.projects.map(x=>[x.id,decisionItems(cache.get(x.id))]));
  const count=[...inbox.values()].reduce((n,list)=>n+list.length,0);
  const links=[['home','home','项目运行'],['intake','inbox','搭档'],['dispatch','trail','全局调度'],['portfolio','folder','主管摘要'],['memory','file','记忆中心'],['background','trail','后台任务'],['inbox','inbox','待我确认']];
  $('#nav').innerHTML=links.map(([v,i,t])=>'<a class="nav-item" href="'+path(v)+'"'+(r.kind===v?' aria-current="page"':'')+'>'+icon(i)+'<span>'+t+'</span>'+(v==='inbox'&&count?'<span class="nav-count">'+count+'</span>':'')+'</a>').join('');
  $('#rail-projects').innerHTML=global.projects.length?global.projects.map((x,i)=>'<a class="project-link" href="'+path('project',x.id)+'"'+(x.id===r.pid?' aria-current="page"':'')+'><span class="project-color palette-'+(i%4)+'"></span>'+railTitle(x,name(x))+'</a>').join(''):'<p class="rail-empty">这里会显示你创建的项目。</p>';
  $('#rail-bottom').innerHTML='<a class="settings-link" href="#settings"><span class="token">'+esc([...String(profile?.display_name ?? '搭')][0])+'</span><span class="label-trunc">'+esc(profile?.display_name ?? '设置你的搭档')+'</span>'+icon('settings')+'</a>';
  if(failure){setPage(heading('本机工作区','没有读到工作区',failure,button('refresh','重新加载','primary')),'打开失败');return;}
  if(r.kind==='memory'){renderMemoryCenter();return;}
  if(r.kind==='dispatch'){renderDispatch();return;}
  if(r.kind==='home'){renderProjectOps(inbox,name);return;}
  if(r.kind==='background'){renderBackgroundJobs();return;}
  if(r.kind==='intake'){renderIntake();return;}
  if(r.kind==='portfolio'||r.kind==='projects'){renderPortfolio(name);return;}
  if(r.kind==='inbox'){renderInbox(r.pid,inbox,count,name);return;}
  if(r.kind==='settings'){renderSetup(true);return;}
  if(!p){setPage(heading('项目工作室','未找到项目','可能还没加载完，或项目不属于这个工作区。',button('refresh','刷新','primary')),'项目');return;}
  if(r.kind==='project'){renderConversation(p,null);focusMemorySource(r.id);return;}
  if(r.kind==='ops'){renderOps(p);return;}
  if(r.kind==='stages'){renderProject(p,inbox.get(p.id));return;}
  if(r.kind==='release'){renderRelease(p);return;}
  if(r.kind==='links'){renderLinks(p);return;}
  if(r.kind==='group'){
    const node=p.nodes.find(n=>n.id===r.id);
    if(node&&p.status==='active')renderConversation(p,node);
    else setPage(heading('项目分组','分组对话尚未开放',node?'先在项目计划中确认分组并开工。':'这个分组不在当前项目。','<a class="button primary" href="'+path('stages',p.id)+'">查看项目计划</a>'),'项目分组',[[path('project',p.id),p.name]]);
    return;
  }
  const work=workItems(p).find(x=>x.id===r.id);
  if(work){renderWork(p,work);focusMemorySource(r.ref,true);return;}
  setPage(heading('项目工作室','未找到交付项','请返回项目选择其他交付项。', '<a class="button primary" href="'+path('project',p.id)+'">返回项目</a>'),'交付项',[[path('project',p.id),p.name]]);
}
function details(title,body){return '<details class="details"><summary>'+esc(title)+'</summary><div>'+body+'</div></details>';}
const pre=(value)=>'<pre>'+esc(JSON.stringify(value,null,2))+'</pre>';
function changePreview(p,c) {
  const cmd=p.reallocation_commands?.find(m=>m.id===c.id);
  const slots=new Map(workItems(p).map(w=>[w.id,w.title]));
  const list=(ids)=>ids.length?ids.map(i=>esc(slots.get(i)??i)).join('、'):'无';
  return '<div class="callout"><h3>待你批准的返工范围</h3><p>改动原因：'+esc(c.reason)+'</p><ul class="statlist"><li><strong>需要返工</strong>'+list(Object.keys(c.rework))+'</li><li><strong>等待更新</strong>'+list(c.waiting)+'</li><li><strong>保持不变</strong>'+list(c.keep)+'</li></ul><div class="actions">'+button(cmd?'confirm-reallocation':'approve-change','确认此返工范围','primary','data-change="'+esc(c.id)+'"')+'</div></div>';
}

let lastMemoryFocus='';
function focusMemorySource(id,approval=false){
  const hash=location.hash;
  if(!id||lastMemoryFocus===hash)return;
  const item=approval?[...document.querySelectorAll('details')].find(x=>x.textContent.includes(id)):
    [...document.querySelectorAll('[data-memory-note]')].find(x=>x.dataset.memoryNote===id);
  if(!item)return;
  lastMemoryFocus=hash;if(approval)item.open=true;
  requestAnimationFrame(()=>{item.scrollIntoView({block:'center'});if(!approval)item.focus({preventScroll:true});});
}
const experienceLabels={retrospective:'结案复盘',work_style:'仅当前项目做法',cross_project_habit:'用户确认的跨项目习惯'};
const experienceStatus={available:'可用',expired:'已过期',revoked:'已撤回',stale:'来源已变更',superseded:'已被新版替代',cleared:'已清除'};
const memoryTopics={documents:'文档与资料',media:'影像与设计',software:'软件与自动化',general:'其他通用工作'};
function topicOptions(selected=''){
  return '<option value="">不匹配跨项目习惯</option>'+Object.entries(memoryTopics).map(([code,title])=>
    '<option value="'+code+'"'+(code===selected?' selected':'')+'>'+esc(title)+'</option>').join('');
}
function recordEvidence(e,source){
  if(e.requirement_sources)return '<p class="talk-local">需求回顾的核实来源：'+e.requirement_sources.map((r,i)=>
    '<a class="tiny-link" href="'+(r.scope?path('group',r.project,r.scope,r.note):path('project',r.project,r.note))+'">用户原话 '+(i+1)+' ↗</a> · '+esc(r.sha256.slice(0,12))).join('；')+'</p>';
  if(e.note_id)return '<p class="talk-local">原始用户留言 · <a class="tiny-link" href="'+path('project',source,e.note_id)+'">定位到来源留言 ↗</a> · 指纹 <code>'+esc(e.note_sha256.slice(0,12))+'</code></p>';
  return '<p class="talk-local">'+(e.outcome==='failed'?'失败 · 已确认进程退出':'完成 · 已审核')+' · <a class="tiny-link" href="'+
    path('work',source,e.slot_id,e.run_id)+'">'+esc(e.slot_title)+' V'+esc(e.version)+' 的审批依据 ↗</a> · '+(e.artifact_sha256?'批准件 '+esc(e.artifact_sha256.slice(0,12)):'退出事件 '+esc(e.exit_event))+'</p>';
}
function experienceCopy(w){
  const scope=w.kind==='work_style'?'仅来源项目，不进入别的项目候选':w.kind==='retrospective'?'只在明确选择该结案项目时可参考':
    '仅你声明的同类项目 · '+(memoryTopics[w.topic]??'未设置');
  return '<div class="callout"><h3>'+esc(experienceLabels[w.kind])+' · V'+esc(w.revision??1)+'</h3>'+
    (w.body.cleared?'<p>已清除正文，不再回读或推荐。</p>':'<p>'+esc(w.body.text)+'</p>')+
    (w.body.improvement?'<p><strong>下次：</strong>'+esc(w.body.improvement)+'</p>':'')+
    (w.why?'<p><strong>你确认的适用理由：</strong>'+esc(w.why)+'</p>':'')+
    (w.match_reason?'<p><strong>为什么在这里：</strong>'+esc(w.match_reason)+'</p>':'')+
    recordEvidence(w.evidence,w.source_project)+
    '<p class="talk-local">'+esc(scope)+(w.expires_on?' · 停止推荐：'+esc(w.expires_on):'')+'</p>'+
    details('查看首次来源编号与指纹',pre(w.evidence));
}
function memoryRecordButtons(w){
  const attrs='data-record="'+esc(w.id)+'" data-source="'+esc(w.source_project)+'"';
  return '<div class="actions">'+
    (['available','expired'].includes(w.status)?button('revise-memory','修订成新版本','quiet',attrs):'')+
    (w.status==='available'?button('revoke-experience','撤回推荐','quiet',attrs):'')+
    (w.status!=='cleared'?button('clear-memory','清除记忆','quiet',attrs):'')+'</div>';
}
function renderMemoryCenter(){
  const rows=global.memory_center??[];
  const kinds=Object.keys(experienceLabels);
  const projectLinks=global.projects.length?'<p>从当前项目真实发生的留言或结案记录登记：'+global.projects.map(x=>
    '<a class="tiny-link" href="'+path('stages',x.id)+'">'+esc(x.name)+'</a>').join(' · ')+'</p>':'<p>先建第一个项目；这里不会替你推断偏好。</p>';
  const list=kinds.map(kind=>{
    const entries=rows.filter(w=>w.kind===kind);
    return '<section class="stage"><div class="stage-head"><h2>'+esc(experienceLabels[kind])+'</h2></div>'+
      (entries.length?entries.map(w=>experienceCopy(w)+'<p>来源：'+esc(w.source_name)+' · '+esc(experienceStatus[w.status])+'</p>'+
        memoryRecordButtons(w)+'</div>').join(''):emptyNote('还没有记录。'))+'</section>';
  }).join('');
  const candidates=global.requirement_candidates??[];
  const review='<section class="stage"><div class="stage-head"><h2>需求回顾 · 记忆待审</h2></div>'+
    '<p>默认关闭。先在项目主管对话标记准确原话，再到后台任务选择项目和时间窗。候选不写记忆，不给模型，不影响执行。</p>'+
    '<div class="actions"><a class="button" href="#background">设置需求回顾</a></div>'+
    (candidates.length?candidates.map(r=>{
      const can=r.status==='pending', conflict=r.kind==='conflict',op='data-candidate="'+esc(r.id)+'"';
      const label={pending:conflict?'意见冲突':'有重复证据',conflicted:'发现相反证据 · 暂不可采用',
                   ignored:'已忽略',adopted:'已人工采用',expired:'已过期',stale:'来源无效'}[r.status];
      const evidence=(can||r.status==='conflicted')?'<ul class="statlist">'+r.sources.map(w=>
        '<li><a href="'+(w.scope?path('group',w.project,w.scope,w.note):path('project',w.project,w.note))+'">'+esc(w.project_name)+' · '+esc(w.kind==='revision'?'已批准改令':'用户原话')+
        '</a><p>「'+esc(w.excerpt)+'」 · '+esc(w.direction==='require'?'要求':'避免')+
        '</p><small>'+esc(new Date(w.at*1000).toLocaleString('zh-CN'))+' · '+esc(w.sha256.slice(0,12))+
        '</small>'+button('clear-review-source','清除此来源','quiet','data-source="'+esc(w.project)+'" data-note="'+esc(w.note)+'"')+'</li>').join('')+'</ul>':'';
      return '<article class="callout requirement-candidate" data-candidate="'+esc(r.id)+'"><h3>'+esc(r.label)+'</h3>'+
        '<p>'+esc(label)+' · 检查范围：'+esc(r.scope.map(p=>p.name).join('、'))+'</p>'+
        (can?'<p>'+(conflict?'不能采用：两个明确反馈互相矛盾，请回到原话标记更正。':
          '建议只在登记来源的项目内使用；扩成同类项目需另选类型、说明适用边界。')+'</p>':'')+evidence+
        (can?'<div class="actions">'+(!conflict?button('adopt-requirement','采用为记忆','primary',op):'')+
          button('ignore-requirement','忽略候选','quiet',op)+'</div>':'')+'</article>';
    }).join(''):emptyNote('还没有候选；同一事项至少要有两条独立且真实确认的来源。'))+'</section>';
  setPage(heading('本机工作区','记忆中心','只有你确认的做法才会保存。')+review+projectLinks+list,'记忆中心');
}
function experiencePanel(p){
  const draft=p.status==='draft',closure=p.experience_closure?.kind;
  const notes=(p.conversations??[]).some(n=>!n.scope&&n.purpose==='note'&&n.delivery_status==='received'&&!n.synthetic_requested);
  const own=(p.project_experience??[]).map(w=>experienceCopy(w)+'<p>'+esc(experienceStatus[w.status])+'</p>'+memoryRecordButtons(w)+'</div>').join('');
  const adopted=(p.experience_adoptions??[]).map(w=>experienceCopy(w)+'<p>从「'+esc(w.source_name)+'」明确采用至简报 V'+esc(w.adopted_in_version)+
    ' · 历史快照'+(w.current_source_status&&w.current_source_status!=='available'?' · '+esc(experienceStatus[w.current_source_status]):'')+'</p></div>').join('');
  const view=experiencePreview?.target===p.id&&experiencePreview.version===p.version?experiencePreview:null;
  const pick=draft&&global.projects.some(y=>y.id!==p.id)?'<div class="actions"><label>来源项目（选填） <select id="experience-source" data-saved-value="'+esc(view?.source??'')+'"><option value="">请选择</option>'+
    global.projects.filter(y=>y.id!==p.id).map(y=>'<option value="'+esc(y.id)+'"'+(view?.source===y.id?' selected':'')+'>'+esc(y.name)+'</option>').join('')+
    '</select></label>'+button('preview-experience','查看经验候选')+'</div>':'';
  const candidate=w=>experienceCopy(w)+button('adopt-experience','采用到本项目简报','primary','data-record="'+esc(w.id)+'"')+'</div>';
  const historical=view?'<div class="experience-candidates"><h3>「'+esc(view.name)+'」的复盘参考</h3>'+
    (view.records.length?view.records.map(candidate).join(''):emptyNote('这个来源没有可采用的复盘。'))+'</div>':'';
  const matched=draft?'<div class="experience-recommendations"><h3>本简报可参考的跨项目习惯</h3><div class="actions">'+
    '<label>本简报工作类型 <select id="memory-topic" data-saved-value="'+esc(p.memory_topic??'')+'">'+topicOptions(p.memory_topic)+'</select></label>'+button('set-memory-topic','按工作类型查看')+
    '</div>'+(p.memory_recommendations?.length?p.memory_recommendations.map(candidate).join(''):emptyNote(
      p.memory_topic?'没有在此范围内有效的已确认习惯。':'未选择类型，不做跨项目推荐。'))+'</div>':'';
  return '<section class="stage" id="project-experience"><div class="stage-head"><h2>复盘与工作方式</h2><div class="actions">'+
    (notes?button('record-work-style','记录本项目工作方式','quiet')+button('record-cross-habit','确认跨项目习惯','quiet'):'')+
    (['completed','verification_completed','blocked'].includes(closure)?button('record-retro','写项目复盘','quiet'):'')+
    '</div></div><p class="talk-local">建议先解释范围，由你采用。不会自己改审批、启动任务或进入模型。</p>'+
    matched+pick+historical+adopted+own+'</section>';
}

function deliveryQuery(p) {
  const d=p.delivery_status;
  if(!d || !/^[0-9a-f]{32}$/.test(p.id) || !/^[0-9a-f]{64}$/.test(d.revision))return '';
  const port=' --port '+Number(location.port||80);
  return details('用命令行查询本项目交付（只读）',
    '<p>在解压目录另开终端，第一条立即查询，第二条最多等待 60 秒。遇到待审即返回，不会代审，超时不会停止工作。</p>'+
    '<pre>python3 launch.py job status '+p.id+port+'\npython3 launch.py job wait '+p.id+port+
    ' --revision '+d.revision+' --timeout 60</pre><p>返工换版后请重新查询。验收通过不等于获准对外发送。</p>');
}
function renderProject(p,items) {
  const allWork=workItems(p), approved=allWork.filter(w=>w.status==='approved').length, drafting=p.status==='draft';
  const titleActions=drafting?button('edit-draft-goal','调整项目目标')+button('add-node','新增计划分组')+button('start-project','确认计划并开工','primary',p.nodes.length?'':'disabled'):'';
  const bars='<div class="progress-strip"><div><strong>'+approved+' / '+allWork.length+' 项已通过</strong> '+(p.delivery_status?tag(p.delivery_status.state):'')+'<span class="row-sub">'+(drafting?'计划草稿：现在可调整分组；确认后才开放分组对话':items.length?decisionLink(p,items):'按列表进入阶段查看')+'</span></div><progress aria-label="交付通过进度" value="'+approved+'" max="'+Math.max(1,allWork.length)+'"></progress></div>';
  const stages=p.nodes.map(n=>{
    const ws=allWork.filter(w=>w.exact?w.node===n.id:w.id===n.id);
    const configuring=Array.isArray(p.slots)&&drafting&&!n.run&&!n.dependencies?.length;
    const repairing=p.status==='active'&&!n.run&&!n.dependencies?.length&&!ws.some(w=>w.exact);
    const nodeRow=ws.length===1&&!ws[0].exact&&configuring?emptyNote('可为该分组登记交付项，并连接其它分组的具体成果。'):ws.map(w=>drafting&&w.exact?'<div class="stage-slot">'+workRow(p,w)+button('edit-draft-slot','编辑交付约定','quiet','data-slot="'+esc(w.id)+'"')+'</div>':workRow(p,w)).join('');
    const data='data-node="'+esc(n.id)+'"';
    const controls=drafting?button('role-model','模型','quiet','data-role="group" '+data)+button('rename-group','改名','quiet',data)+button('remove-group','移除','quiet',data)+
      (configuring?button('add-slot','添加交付项','quiet',data):''):
      '<a class="tiny-link" href="'+path('group',p.id,n.id)+'">进入对话 ↗</a>'+
        (repairing?button('add-slot','补齐旧版空分组','quiet',data+' data-recovery="true"'):'');
    return '<section class="stage"><div class="stage-head"><h2>'+esc(n.title)+'</h2><div class="actions">'+controls+'</div></div>'+nodeRow+'</section>';
  }).join('');
  const revisions=(p.draft_plan_history??[]).slice().reverse().map(h=>'<li><strong>V'+esc(h.from_version)+' → V'+esc(h.to_version)+'</strong> '+esc(h.reason)+
    '<p>'+esc(h.before.goal??h.before.acceptance??h.before.name)+' → '+esc(h.after.goal??h.after.acceptance??h.after.name)+'</p>'+
    (h.note?'<a class="tiny-link" href="'+path('project',p.id)+'">查看原主管对话 ↗</a>':'')+'</li>').join('');
  const reviewed=p.plan_approval;
  const provenance=drafting?'<p class="talk-local">草案 V'+esc(p.draft_plan?.body.version??p.version)+' · 你可以先 <a class="tiny-link" href="'+path('project',p.id)+'">和主管梳理</a>，修改目标、交付及验收要求。开工前不会派发交付任务。</p>':
    reviewed?'<p class="talk-local">已明确确认草案 V'+esc(reviewed.version)+' · 指纹 '+esc(reviewed.sha256.slice(0,12))+'</p>':'';
  const accepted=(p.slot_events??[]).filter(e=>e.kind==='draft_plan_candidate_adopted').map(e=>e.payload).reverse();
  const adoptions=accepted.map(e=>'<li><strong>V'+esc(e.from_version)+' → V'+esc(e.to_version)+'</strong> 采用主管候选 · '+esc(e.model)+
    '<p>草案指纹 '+esc(e.after_sha256.slice(0,12))+'，不代表开工或提交产物。<a class="tiny-link" href="'+path('project',p.id)+'">查看来源 ↗</a></p></li>').join('');
  const chronology=revisions||adoptions?details('查看草案修改记录','<ul class="statlist">'+adoptions+revisions+'</ul>'):'';
  const phaseLabels=p.draft_plan?.body.stages??p.plan_approval?.body.stages??[];
  const stageLine=phaseLabels.length?'<p class="talk-local"><strong>计划阶段：</strong>'+phaseLabels.map(x=>esc(x.title)).join(' → ')+'</p>':'';
  const technical=details('查看项目事件',pre([...(p.events??[]),...(p.slot_events??[])]))+(p.usage_ledger?details('查看本机计量记录','<p>原始本机计量；没有返回的字段不等于 0，也不是服务商账单。</p>'+pre(p.usage_ledger)):'');
  setPage(heading('项目概览',p.name,p.goal,titleActions) +projectNav(p,'stages')+provenance+stageLine+experiencePanel(p)+bars+deliveryQuery(p)+(stages||emptyNote('还没有计划分组。先在主管对话里理顺要做的事，然后按本项目新增分组。'))+chronology+technical,'项目计划',[[path('project',p.id),p.name]]);
}
const cardFields=[['done','已做完什么'],['blocked','卡在哪'],['tried','试过什么，不要重复'],['next','下一步'],['acceptance','怎样算通过']];
function attemptTrail(p,w) {
  if(!w.task_id||!w.run||!(w.attempt>1||w.run.stop_reason==='dispatch_interrupted'))return '';
  const rows=p.slot_history.filter(h=>h.task_id===w.task_id);
  rows.push({run:w.run.id,attempt:w.attempt,state:w.status,stop_reason:w.run.stop_reason});
  return '<section class="callout"><h3>同版接力记录</h3><p>子任务 <code>'+esc(w.task_id)+'</code></p><ol>'+
    rows.map(r=>'<li><strong>第 '+esc(r.attempt)+' 次尝试</strong> · '+
      (r.stop_reason==='dispatch_interrupted'?'本机任务未发送':esc(labels[r.state]?.[0]??r.state))+
      ' · <code>'+esc(r.run.slice(0,12))+'</code></li>').join('')+'</ol></section>';
}
function showHandoff(record,accepted,approved,expired=false) {
  if(!record)return '';
  const c=record.card, e=c.exit, saved=c.saved_approved_work;
  const interrupted=e.event_kind==='dispatch_interrupted';
  const inputs=Object.values(c.approved_inputs).map(x=>'<p>'+esc(x.name)+' · V'+esc(x.version)+' · <code>'+esc(x.sha256.slice(0,12))+'</code></p>').join('')||'<p>本项没有已审核的上游输入。</p>';
  const notes=cardFields.map(([key,label])=>'<div><dt>'+esc(label)+'</dt><dd>'+esc(c.operator_notes[key]??'未记录')+'</dd></div>').join('');
  return '<section class="handoff-card" aria-label="接手交接单"><h3>接手交接单</h3>'+
    '<p>'+ (expired?'这份交接单只留作核对记录，授权已失效，不能原样重试。':accepted?(approved?'后继运行已核对本单；产物已人工审核。':'后继运行已核对本单；产物仍须单独审核。'):interrupted?'派发中断已记录。确认接手后才会再次尝试。':'退出证据已记录；等你确认交接后原样交给后继。') +'</p>'+
    '<dl class="handoff-notes"><div>'+(interrupted?'<dt>派发依据</dt><dd>本机任务未发送 · 事件 '+esc(e.event_seq):
      '<dt>退出证据</dt><dd>进程 '+esc(e.pid??'未记录')+' · 事件 '+esc(e.event_seq)+' · 退出码 '+esc(e.exit_code??'未记录'))+'</dd></div>'+
    '<div><dt>诊断原因</dt><dd>'+esc(c.diagnosed_cause)+'</dd></div>'+
    '<div><dt>最后审核输入</dt><dd>'+inputs+'</dd></div>'+
    '<div><dt>可核对的保存稿</dt><dd>'+(saved?'已审核旧稿 V'+esc(saved.version)+' · <code>'+esc(saved.sha256.slice(0,12))+'</code>（不是本版产物）':'未记录')+'</dd></div>'+
    '<div><dt>最后检查点</dt><dd>'+esc(c.checkpoint??'未记录')+'（不代表产物已完成）</dd></div>'+notes+'</dl>'+
    details('核对完整版本与指纹',pre(record))+'</section>';
}
let diagnosticReview=null;
function diagnosticSection(p,w){
  const choices=p.diagnostic_sources?.[w.id]??[];
  if(!choices.length)return '';
  const show=diagnosticReview?.pid===p.id&&diagnosticReview?.slot===w.id?diagnosticReview.preview:null;
  const recovered=(p.node_diagnostics?.[w.id]??[]).map(x=>{
    const status={completed:'核验完成',not_confirmed:'未能确认启动，不自动重放',starting:'准备执行',running:'核验中',stopped:'已停',stopping:'核验正在停止'}[x.status]??x.status;
    const proof=x.proof, n=proof?.input_count;
    const files=proof?.input_files_read??{};
    return '<li><strong>临时诊断 · '+esc(status)+'</strong> · 来源 V'+esc(x.source.revision)+
      (typeof n==='number'?' · 已核对 '+esc(n)+' 份批准输入':'')+
      (Object.keys(files).length?' · 已复核附件字节':'')+
      (x.run?' · <code>'+esc(x.run.slice(0,12))+'</code>':'')+'</li>';
  }).join('');
  return '<section class="callout node-diagnostic" aria-label="单节点隔离诊断"><h2>单节点隔离诊断</h2>'+
    '<p>从已审的现行或历史运行读取当时锁定的输入。只做本机核验，不改正式版本、下游、主管摘要或模型预算。</p>'+
    button('prepare-diagnostic','查看一版批准输入','quiet')+
    (show?'<div class="plan-preview"><h3>诊断依据 · 正式交付 V'+esc(show.snapshot.revision)+'</h3>'+
      '<p>批准产物 SHA-256 <code>'+esc(show.snapshot.source_sha256)+'</code></p>'+
      (show.snapshot.inputs.length?'<ul class="statlist">'+show.snapshot.inputs.map(x=>'<li><strong>'+esc(x.title)+'</strong> · V'+esc(x.version)+
        '<p>产物 SHA-256 <code>'+esc(x.sha256)+'</code></p>'+x.files.map(f=>'<p>'+esc(f.path)+' · SHA-256 <code>'+esc(f.sha256)+'</code></p>').join('')+'</li>').join('')+'</ul>':
        '<p>这轮正式交付未绑定上游输入。</p>')+
      '<div class="actions">'+button('start-diagnostic','运行临时诊断','primary')+button('dismiss-diagnostic','收起输入预览','quiet')+'</div></div>':'')+
    (recovered?'<ul class="statlist" aria-label="临时诊断执行记录">'+recovered+'</ul>':'')+'</section>';
}

function renderWork(p,w) {
  const status=currentStatus(p,w),run=w.run??null,content=w.exact?w.output?.content:w.latest_artifact?.value;
  const appointment=reservedCopy(global,p,w);
  const reserved=!!appointment;
  const activeCard=p.handoff_cards?.[run?.id], priorCard=p.handoff_cards?.[run?.predecessor];
  const files=Array.isArray(content?.files)?content.files:[];
  const workspaceProof=content?.workspace_execution;
  const textSource=content?.text_source;
  const archivedFrom=textSource?p.slots.find(v=>v.id===textSource.source_slot):null;
  const sourceNote=archivedFrom?'<p>原文：<a href="'+path('work',p.id,archivedFrom.id)+'">'+esc(archivedFrom.name)+' V'+esc(textSource.source_revision)+'</a> · 原样归档，不包含其他附件。</p>':'';
  const workspaceNote=workspaceProof?sourceNote+'<p>本机工具工作区 <code>'+esc(workspaceProof.id.slice(0,12))+'</code> · '+
    (w.workspace_lifecycle?.includes('workspace_removed')?'临时目录已清理，成果已持久保存':'成果已由宿主核对')+'</p>':'';
  const fileList=files.length?'<ul>'+files.map(f=>'<li>'+esc(f.path)+' · '+esc(f.size)+' 字节 · SHA-256 <code>'+esc(f.sha256)+'</code></li>').join('')+'</ul>':'';
  const workNames=new Map(workItems(p).map(i=>[i.id,i.title]));
  const outputHash=w.output?.sha256??w.latest_artifact?.sha256??null;
  let preview, side;
  if(content!==undefined && content!==null){
    const text=typeof content==='string'?content:typeof content.text==='string'?content.text:null;
    preview='<div class="result"><div class="overline">'+(content.provenance==='model_draft'?(content.model_source.provider?modelProvider(content.model_source.provider)+' 初稿 · ':'本机模型初稿 · ')+esc(content.model_source.model):content.executor==='local-qa-fixture'?'本机测试夹具 · 示例成果':'本机实际输出')+'</div>'+(text!==null?'<h2>'+esc(content.title??w.title)+'</h2><p>'+esc(text)+'</p>'+fileList+workspaceNote:pre(content))+'</div>';
  } else {
    const note={draft:'项目还未确认开工。',ready:reserved?'到期后只处理已授权的附件，结果仍需你审核。':'可开启本机执行。此时还没有产物。',waiting:'上游成果未通过审核，系统不允许开始。',stopped:run?.stop_reason==='dispatch_interrupted'?'工作台在派发前中断，本机任务尚未发出。':'旧进程已经退出，未采纳旧结果。',diagnosed:w.archive_grant_expired?'诊断已登记；旧授权已失效。':'诊断已登记，等待指定同版接手。',stopping:'正在等待旧进程真实退出。'};
    preview='<div class="result"><div class="overline">交付预览</div><h2>还没有可审核的产物</h2><p>'+esc(note[status]??'当前节点尚未交付成果。')+'</p></div>';
  }
  const inputs=(w.inputs??w.dependencies??[]).map(i=>workNames.get(i)??i);
  const connect=inputs.length?'<p>接收：'+inputs.map(esc).join('、')+'</p>':'';
  if(status==='review')side='<h2>审核这次交付</h2><p>审核只作用于这里显示的结果。确认后，依赖它的阶段才可以开始。</p><div class="actions">'+button('approve','审核通过','primary')+button('return','退回并说明')+(files.length?button('download-draft','下载待审核稿'):'')+'</div>';
  else if(status==='legacy_review')side='<h2>旧版批准保留，待人工复核</h2><p>查看留存产物与旧审批指纹。你显式确认后系统复算历史输入和产物指纹；不伪造新报告。</p>'+
    '<div class="actions">'+button('revalidate-legacy','复核旧版审批','primary')+'</div>';
  else if(status==='evidence_pending')side='<h2>缺少交付证据</h2><p>已有输出不等于交付。未能核对工作记录、版本或产物指纹，暂不可审核，也不会解锁下游。</p>';
  else if(['stopped','diagnosed','stopping'].includes(status)) {
    const recheck=status==='diagnosed'&&w.archive_grant_expired&&activeCard;
    const stage=recheck?'本机或分组授权已更新，或旧版未记录完整授权。请退回核对，旧授权不会重放。':status==='stopped'?'先登记中断原因，再允许同版本接手。':status==='diagnosed'?'新运行沿用本版本与已核对输入，不启动其他交付项。':'未证实旧进程退出前，不会允许接手。';
    const action=recheck?button('recheck-archive','重新核对归档','primary'):status==='stopped'?button('diagnose',w.exact?'填写交接单':'登记原因','primary'):
      status==='diagnosed'?(w.exact&&!activeCard?button('diagnose','补写交接单','primary'):button('handoff','确认同版接手','primary')):'';
    side='<h2>处理中断</h2><p>'+stage+'</p><ul class="statlist"><li><strong>检查点</strong>'+esc(run?.checkpoint??'未记录')+'</li>'+(run?.cause?'<li><strong>诊断</strong>'+esc(run.cause)+'</li>':'')+'</ul><div class="actions">'+action+'</div>';
  } else if(status==='approved'){
    const changes=(p.pending_changes??[]).filter(c=>c.target===w.id);
    side='<h2>这个成果已通过</h2><p>已审成果保持不动。需要返工时先预览受影响的范围，再决定。</p>'+
      (w.delivery_kind==='business'?'<p>本版交付范围：'+esc(audienceLabel(p.release_audience?.[w.id]))+'。审核不代表可对外。</p><div class="actions">'+
        button('set-audience','设置本版交付范围','quiet','data-slot="'+esc(w.id)+'"')+
        button('download-artifact','下载本机核对副本')+(files.length?'':button('copy-artifact','复制本机原文'))+'</div>':'')+
      (w.exact&&!changes.length?button('propose','预览返工范围'):'')+changes.map(c=>changePreview(p,c)).join('');
  } else if(status==='ready'||status==='returned'){
    const model=w.model_request, business=w.delivery_kind==='business', bound=p.group_models?.[w.node]?.model;
    if(reserved)side='<h2>'+esc(appointment.status==='paused'?'预约已暂停':'已预约一次处理')+'</h2><p>'+
      esc(appointment.copy.source_path)+' → '+esc(appointment.copy.output_name)+'</p><p>原定 '+esc(new Date(appointment.anchor*1000).toLocaleString('zh-CN'))+
      '</p><a class="button" href="#background">查看或取消预约</a>';
    else if(model?.disposition==='open')side='<h2>正在生成模型初稿</h2><p>本项尚无待审成果。已授权模型 '+esc(model.model)+'；收到正文和回执后才会进入人工审核。</p>'+
      button('cancel-model-draft','停止初稿请求','quiet');
    else {
      const previous=model?'<p>上一轮初稿请求：'+esc({cancelled:model.status==='cancelling'?'已登记取消，正在核验本机退出':'已取消采纳，迟到文字不生成交付',project_budget_blocked:'项目额度不足，未派发，可以人工交付',stale:'版本或批准输入已改，不采纳旧稿',failed:'模型没有返回可用完整初稿',verify_unconfirmed:'本地核验未确认'}[model.disposition]??model.disposition)+'。</p>':'';
      side='<h2>准备开始</h2>'+connect+previous+'<div class="actions">'+(business&&bound?button('request-model-draft','请本组模型写初稿','primary'):'')+
        (w.tool_inputs?.length?(!global.workspace_tool_consent?.enabled?'<a class="button" href="#settings">本机附件工具未启用</a>':
          w.workspace_copy_skill_revision?button('workspace-copy','用本机工具处理附件')+button('schedule-copy','预约一次处理','quiet'):
          '<a class="tiny-link" href="'+path('group',p.id,w.node)+'">在分组启用「已审附件整理」后可用本机工具</a>'):'')+
        (w.text_archive?.inputs?.length?(!global.workspace_text_consent?.enabled?'<a class="tiny-link" href="#settings">在本机设置启用正文归档</a>':
          w.workspace_text_skill_revision?button('workspace-text','归档已审正文',bound?'':'primary'):
          '<a class="tiny-link" href="'+path('group',p.id,w.node)+'">在分组启用「已审正文归档」</a>'):'')+
        button('start-work',business?'提交实际业务成品':'开始本机执行',business&&(bound||w.text_archive?.inputs?.length&&global.workspace_text_consent?.enabled&&w.workspace_text_skill_revision)?'':'primary')+'</div>';
    }
  }
  else side='<h2>'+esc((labels[status]??[status])[0])+'</h2>'+connect+'<p>该状态来自本机执行记录。</p>';
  if(!run&&appointment&&['blocked','failed','interrupted'].includes(appointment.history?.[0]?.status)){
    side='<p role="status">上次预约未完成：'+esc(appointment.history[0].report?.reason??'执行中断，请先核对记录')+
      '。未自动重试。<a href="#background">查看记录</a></p>'+side;
  }
  const past=(p.slot_history??[]).filter(h=>h.slot===w.id);
  const audit={
    '输出指纹':outputHash,'当前运行':run?.id??null,'当前进程':run?.pid??null,'退出码':run?.exit_code??null,
    '直接前任':run?.predecessor??null,'版本':w.exact?w.version:null,'第几次尝试':w.attempt??null,
    '已核对输入':run?.inputs_read??null,'交付报告':w.board_evidence??null,'旧运行记录':past,'模型正文来源':content?.model_source??null,'本轮模型请求':w.model_request??null,
  };
  const contract=w.delivery_kind?'<div class="callout"><h3>'+ (w.delivery_kind==='business'?'业务成品':'确定性核验')+
    '</h3><p>'+esc(w.acceptance)+' · '+(w.required===0?'选做':'必交')+'</p></div>':'';
  const rejected=w.last_return?'<div class="callout"><h3>上次退回 · V'+esc(w.last_return.revision)+'</h3><p>'+esc(w.last_return.reason)+
    ' · 原稿指纹 '+esc(w.last_return.old_sha256.slice(0,12))+'</p></div>':'';
  const resumed=run?.predecessor&&run.stop_reason!=='dispatch_interrupted'?'<div class="callout"><h3>已从上一轮接手</h3><p>当前仍是同一交付版本。第 '+esc(w.attempt??'下一')+' 次尝试 · 检查点 '+esc(run.checkpoint??'未记录')+'。</p></div>':'';
  setPage(heading(w.nodeTitle,w.title,'项目：'+p.name,tag(reserved?(appointment.status==='paused'?'copy_paused':'copy_scheduled'):shownState(w,status)))+contract+rejected+'<div class="review-grid">'+preview+'<section class="decision">'+side+'</section></div>'+resumed+attemptTrail(p,w)+showHandoff(activeCard??(run?.stop_reason==='dispatch_interrupted'?null:priorCard),!!priorCard&&content?.handoff_sha256===priorCard.sha256,status==='approved',w.archive_grant_expired)+diagnosticSection(p,w)+details('查看运行与交接依据',pre(audit)),w.title,[[path('project',p.id),p.name]]);
}
function drawAfterUpdate() {
  const active=document.activeElement; const anchor=active.closest?.('a[href^="#"]'), selected=anchor?.getAttribute('href');
  const editor=liveEditor(), top=editor?.getBoundingClientRect().top;
  const openDetails=[...main.querySelectorAll('details[open]:not([data-schedule]):not([data-digest])')].map(d=>d.querySelector('summary').textContent);
  const schedules=new Map([...main.querySelectorAll('details[data-schedule]')].map(d=>[d.dataset.schedule,d.open]));
  // Polling may finish between selecting a memory scope and confirming it. Keep the local choice
  // until the user moves to another view; this is not a persisted recommendation or approval.
  const unsaved=['memory-topic','experience-source'].flatMap(id=>{
    const control=$('#'+id,main);
    return control&&control.value!==control.dataset.savedValue?[[id,control.value]]:[];
  });
  const digests=new Map([...main.querySelectorAll('details[data-digest]')].map(d=>[d.dataset.digest,d.open]));
  render();
  for(const [id,value] of unsaved){
    const control=$('#'+id,main);
    if(control&&[...control.options].some(o=>o.value===value))control.value=value;
    if(control&&active.id===id)control.focus({preventScroll:true});
  }
  for(const d of main.querySelectorAll('details')){
    if(d.dataset.schedule){if(schedules.has(d.dataset.schedule))d.open=schedules.get(d.dataset.schedule);}
    else if(d.dataset.digest){if(digests.has(d.dataset.digest))d.open=digests.get(d.dataset.digest);}
    else d.open=openDetails.includes(d.querySelector('summary').textContent);
  }
  if(editor?.isConnected){
    const scroll=editor.closest('#scope-drawer')??document.scrollingElement;
    scroll.scrollTop+=editor.getBoundingClientRect().top-top;
  }
  if(selected) [...document.querySelectorAll('a[href^="#"]')].find(a=>a.getAttribute('href')===selected&&!a.closest('[inert]'))?.focus();
  else if(active!==document.body&&!active.isConnected&&!unsaved.some(([id])=>id===active.id)) main.focus({preventScroll:true});
}
// A timer must never invalidate the previous read just because one poll interval elapsed.
// Manual refresh and post-action reads can supersede it immediately.
let readingState=0;
async function refresh(background=false) {
  const defer=()=>working || dialog.open || (background &&
    document.activeElement?.matches('textarea, input, select')&&!liveEditor());
  if(defer())return;
  const g=++generation;
  readingState=g;
  try {
    const data=await get();const next = new Map();
    for(let i=0;i<data.projects.length;i+=4){
      const list=await Promise.all(data.projects.slice(i,i+4).map(p=>get(p.id)));
      if(g!==generation)return;
      for(const k of list)next.set(k.project.id,k.project);
    }
    if(g!==generation || defer())return;
    if(background && !global.startup_health?.restored_inspection_only &&
        document.querySelector('form.talk-composer button[type=submit]:disabled, #intake-form button[type=submit]:disabled, #dispatch-form button[type=submit]:disabled'))return;
    const changed=(['work','background'].includes(route().kind)&&JSON.stringify(data.background_jobs??[])!==JSON.stringify(global.background_jobs??[]))||(route().kind==='dispatch'&&JSON.stringify(data.global_dispatch??[])!==JSON.stringify(global.global_dispatch??[]))||JSON.stringify(data.requirement_candidates??[])!==JSON.stringify(global.requirement_candidates??[])||JSON.stringify(data.memory_center??[])!==JSON.stringify(global.memory_center??[])||JSON.stringify(data.workspace_intake??[])!==JSON.stringify(global.workspace_intake??[])||JSON.stringify([...cache.values()])!==JSON.stringify([...next.values()]) ||
      JSON.stringify(global.projects)!==JSON.stringify(data.projects)||JSON.stringify(global.profile)!==JSON.stringify(data.profile)||JSON.stringify(global.partner_model)!==JSON.stringify(data.partner_model)||JSON.stringify(global.startup_health)!==JSON.stringify(data.startup_health)||JSON.stringify(global.workspace_tool_consent)!==JSON.stringify(data.workspace_tool_consent)||JSON.stringify(global.workspace_text_consent)!==JSON.stringify(data.workspace_text_consent)||!!failure;
    cache=next;global=data;failure='';
    if(!background||changed)drawAfterUpdate();
  } catch(e) {
    if(g!==generation)return;
    if(background){toast('暂时没有更新：'+e.message);return;}
    failure=e.message;render();
  } finally {
    if(readingState===g)readingState=0;
  }
}
const field=(title,name,value='',max=160)=>'<label>'+esc(title)+'<input name="'+name+'" required maxlength="'+max+'" value="'+esc(value)+'"></label>';
const textarea=(title,name,value='',max=2000)=>'<label>'+esc(title)+'<textarea name="'+name+'" required maxlength="'+max+'">'+esc(value)+'</textarea></label>';
function confirmForm(title,description,form,verb,submit) {
  const old=document.activeElement;
  dialog.innerHTML='<div class="dialog-inner"><header><h2 id="dialog-title">'+esc(title)+'</h2><button type="button" class="icon-button" data-act="close-dialog" aria-label="关闭">×</button></header><form><p>'+esc(description)+'</p>'+form+'<p class="error" role="alert" hidden></p><div class="actions">'+button('close-dialog','取消')+'<button type="submit" class="button primary">'+esc(verb)+'</button></div></form></div>';
  dialog.showModal();
  ($('input:not([type="checkbox"]),textarea',dialog)??$('button[type="submit"]',dialog)).focus();
  dialog.addEventListener('close',()=>{if(old?.isConnected)old.focus();else main.focus({preventScroll:true});},{once:true});
  $('form',dialog).addEventListener('submit',async (event)=>{
    event.preventDefault();
    const btn=$('button[type="submit"]',dialog), err=$('.error',dialog), data=new FormData(event.currentTarget);
    btn.disabled=true;err.hidden=true;
    try {
      const where=await submit(data);
      dialog.close();
      if(where&&location.hash!==where)location.hash=where;
      else drawAfterUpdate();
    } catch(e){err.textContent=e.message;err.hidden=false;}
    finally {btn.disabled=false;}
  });
}
function openNew(goal) {
  const profile=global.profile;
  confirmForm('新建项目','先确认项目名称和目标。保存草稿不会启动任何执行进程。',
    (!profile?field('给搭档起个名字','partner','',80):'')+field('项目名称','name')+textarea('这次的目标','goal',goal,5000),'保存项目草稿',async data=>{
    if(!global.profile) await action('save_profile',null,null,null,{display_name:data.get('partner'),provider:'local',model:'builtin'});
    const next=await action('create_project',null,null,null,{name:data.get('name'),goal:data.get('goal')});
    thought='';return path('project',next.project.id);
  });
}
const logReason=(title,desc,verb,submit)=>confirmForm(title,desc,textarea('原因','reason'),verb,fd=>submit(fd.get('reason')));
function deps(list,selected=[]){return list.length?'<fieldset><legend>依赖哪些已有成果（选填）</legend>'+list.map(x=>
  '<label><input type="checkbox" name="input" value="'+esc(x.id)+'"'+(selected.includes(x.id)?' checked':'')+'> '+esc(x.title)+'</label>').join('')+'</fieldset>':'';}
function contractOptions(w={}){
  return '<label>交付类别<select name="delivery_kind"><option value="business">业务成品（你提供原文或文件）</option>'+
    '<option value="verification"'+(w.delivery_kind==='verification'?' selected':'')+'>确定性核验</option></select></label>'+
    '<label><input type="checkbox" name="optional"'+(w.required===0?' checked':'')+'> 选做交付项</label>';
}
function draftReason(p){
  const notes=(p.conversations??[]).filter(n=>!n.scope&&n.delivery_status==='received');
  const refs=notes.length?'<label>对应的主管留言（选填）<select name="note"><option value="">不引用</option>'+notes.map(n=>
    '<option value="'+esc(n.id)+'">'+esc(n.body.slice(0,90))+'</option>').join('')+'</select></label>':'';
  return textarea('为什么调整','reason')+refs;
}
function planPreview(plan){
  if(!plan)return '';
  const names=new Map(plan.groups.flatMap(g=>g.deliverables.map(s=>[s.id,s.name])));
  return '<section class="plan-preview" aria-label="开工计划快照"><p><strong>草案 V'+esc(plan.version)+' · 目标：</strong>'+esc(plan.goal)+'</p>'+((plan.working_context??[]).length?'<h3>这版简报已明确采用的参考</h3><ul>'+plan.working_context.map(w=>'<li>'+esc(w.body.text)+' · 来源 '+esc(w.source_name)+'</li>').join('')+'</ul>':'')+
    (plan.groups.map(g=>'<h3>'+esc(g.title)+'</h3>'+(g.deliverables.length?
      '<ul class="statlist">'+g.deliverables.map(w=>'<li><strong>'+esc(w.name)+'</strong> · '+(w.required===0?'选做':'必交')+' · '+
        (w.kind==='business'?'业务成品':'核验')+(w.stage?' · 阶段 '+esc(w.stage):'')+'<p>'+esc(w.acceptance??'未写验收标准')+'</p>'+
        (w.inputs.length?'<p>先等：'+w.inputs.map(i=>esc(names.get(i)??i)).join('、')+'</p>':'')+'</li>').join('')+'</ul>':
      '<p>还没填写必交项，暂不能开工。</p>')).join(''))+'</section>';
}
function planDifference(c,source){
  const proposal=c.proposal, groups=new Map(proposal.groups.map(g=>[g.key,g.title]));
  const tasks=new Map(proposal.deliverables.map(w=>[w.key,w.name]));
  const groupsLine=proposal.groups.map(g=>esc(g.title)+(c.existing_groups.includes(g.title)?'（沿用）':'（新增）')).join('、');
  const goal=proposal.goal&&proposal.goal!==c.before_goal?'<p><strong>原目标：</strong>'+esc(c.before_goal)+'</p><p><strong>候选目标：</strong>'+esc(proposal.goal)+'</p>':
    '<p><strong>目标不改：</strong>'+esc(c.before_goal)+'</p>';
  const phases=proposal.stages.map(s=>'<h3>'+esc(s.title)+(c.existing_stages.includes(s.title)?' · 沿用阶段':' · 新阶段')+'</h3><ul class="statlist">'+
    proposal.deliverables.filter(w=>w.stage===s.key).map(w=>'<li><strong>'+esc(w.name)+'</strong> · '+esc(groups.get(w.group))+' · '+
     (w.kind==='business'?'业务成品':'核验')+' · '+(w.required?'必交':'选做')+'<p>'+esc(w.acceptance)+'</p>'+
     (w.inputs.length?'<p>依赖：'+w.inputs.map(i=>esc(tasks.get(i)??c.existing_slots[i])).join('、')+'</p>':'')+'</li>').join('')+'</ul>').join('');
  return '<section class="plan-preview" aria-label="候选计划差异"><p>基于草案 V'+esc(c.base_version)+'；以下是待采用的内容，现有交付项不变。</p>'+
    '<p><strong>对应原话：</strong>'+esc(source.body)+'</p>'+goal+'<p><strong>分组：</strong>'+groupsLine+'</p>'+phases+'</section>';
}
function reservedCopy(state,p,w) {
  return !w.run&&(state.background_jobs??[]).find(j=>j.project===p.id&&j.copy?.slot===w.id&&
    j.copy.revision===w.version&&['paused','active'].includes(j.status));
}

// Reuse the project's approved preview. No attachment reads; no new call until explicit submit.
function confirmModelDraft(p,w) {
  const binding=p.group_models?.[w.node], request=crypto.randomUUID();
  if(!binding?.model||w.delivery_kind!=='business'||w.status!=='ready')throw Error('交付或接收方已变，请重新核对');
  const sources=new Map(workItems(p).map(row=>[row.id,row]));
  if(w.inputs.length&&!w.approved_inputs_sha256)throw Error('上游尚未批准，请先核对');
  const details=w.inputs.map(id=>{
    const row=sources.get(id), data=row.output.content;
    const files=data.files??[];
    const scope=files.length?'仅清单，'+files.length+' 份，不发送文件内容':'会发送全文';
    const shown=files.length?files.map(f=>'<p>'+esc(f.path)+' · '+esc(f.size)+' 字节<br>SHA-256：'+esc(f.sha256)+'</p>').join(''):'<p>'+esc(data.text??'')+'</p>';
    return '<details><summary>'+esc(row.nodeTitle)+' / '+esc(row.title)+' V'+esc(row.version)+' · '+scope+'</summary>'+
      shown+'<p>批准指纹：'+esc(row.output.sha256)+'</p></details>';
  }).join('');
  const preview='<div class="plan-preview" aria-label="本轮初稿发送范围">'+
    '<p><strong>'+esc(p.name)+' · '+esc(w.nodeTitle)+' / '+esc(w.title)+' V'+esc(w.version)+'</strong></p>'+
    '<p>接收方：'+esc(routeLabel(binding))+'（设置 V'+esc(binding.revision)+'）</p>'+
    '<details><summary>交付名称和版本、验收要求及返工说明</summary><p>'+esc(w.acceptance)+
    (w.reason?'</p><p>'+esc(w.reason):'')+'</p></details>'+
    (details?'<p>所有列出的上游均会发送名称、版本和批准指纹。附件只发文件名、大小和指纹。</p>'+details:'<p>无上游输入。</p>')+'</div>';
  return confirmForm('授权本组模型写初稿','仅本次发送下列资料和你填写的要求。结果仍需审核。',preview+
    textarea('本轮初稿要求','instruction','',2000),'授权生成初稿',async data=>{
      await action('request_model_draft',p.id,w.id,w.version,{instruction:data.get('instruction'),
        client_id:request,binding_revision:binding.revision,inputs_sha256:w.approved_inputs_sha256});
    });
}

// A dashboard refresh is not a grant. Read the target and current authorization together
// when opening; never replace a user's open confirmation or retry their submission.
let deliveryDialogRequest=0;
async function openDeliveryForm(actionName,projectId,target) {
  const origin=location.hash, sequence=++deliveryDialogRequest;
  const snapshot=await get(projectId);
  if(origin!==location.hash||sequence!==deliveryDialogRequest||dialog.open||working)return;
  const p=snapshot.project, w=workItems(p).find(x=>x.id===target.id);
  if(!w||p.id!==projectId||p.status!=='active'||w.node!==target.node||w.version!==target.version||
      !['ready','returned'].includes(w.status)||w.model_request?.disposition==='open'||reservedCopy(snapshot,p,w))
    throw Error('交付项或预约已变化，请先刷新再核对');
  if(actionName==='request-model-draft')return confirmModelDraft(p,w);
  const text=actionName==='workspace-text';
  const host=text?snapshot.workspace_text_consent:snapshot.workspace_tool_consent;
  const skill=text?w.workspace_text_skill_revision:w.workspace_copy_skill_revision;
  const summary='<p><strong>'+esc(p.name)+'（'+esc(p.id.slice(0,8))+'） · '+esc(w.nodeTitle)+' · '+esc(w.title)+' V'+esc(w.version)+'</strong></p>'+
    '<p>本机授权 V'+esc(host?.revision)+' · 分组技能 V'+esc(skill)+'</p>';
  if(text){
    const archive=w.text_archive;
    if(!host?.enabled||!skill||!archive?.inputs?.length)throw Error('正文归档条件已变，请刷新');
    const upstream=new Map(workItems(p).map(x=>[x.id,x.nodeTitle]));
    const options=archive.inputs.map(x=>'<option value="'+esc(x.id)+'">'+esc(upstream.get(x.id))+' / '+esc(x.name)+' V'+esc(x.version)+' · '+esc(x.bytes)+' 字节 · '+esc(x.sha256.slice(0,12))+
      (archive.inputs.length>1?' · '+esc(x.id.slice(0,8)):'')+'</option>').join('');
    const content='<label>已审原文<select name="source" required>'+(archive.inputs.length>1?'<option value="">请选择一份原文</option>':'')+options+'</select></label>';
    return confirmForm('归档已审正文','本机核验全部已审输入，只把所选原文保存为一份 UTF-8 文本。保留空格与换行，不调用模型。结果仍待审核，不会自动发布。',
      summary+
      content+field('文件名（须以 .txt 结尾）','name','',120),'确认归档一次',async data=>{
        const source=archive.inputs.find(x=>x.id===data.get('source'));
        if(!source)throw Error('请选择已审原文');
        await action('start_slot',p.id,w.id,w.version,{workspace_tool:{name:'archive_approved_text',source_slot:source.id,output_name:data.get('name'),
          skill_revision:skill,consent_revision:host.revision,inputs_sha256:archive.inputs_sha256}});
      });
  }
  if(actionName==='workspace-copy'||actionName==='schedule-copy'){
    const later=actionName==='schedule-copy',rid=crypto.randomUUID(),consent=host?.revision;
    if(!host?.enabled)throw new Error('请先在本机设置中启用附件工具');
    const files=(w.tool_inputs??[]).flatMap(source=>source.files.map(f=>({source,f})));
    if(!files.length||!w.tool_inputs_sha256||!skill)throw Error('附件条件已变，请刷新');
    const groups=new Map(workItems(p).map(x=>[x.id,x.nodeTitle]));
    const list=files.map(({source,f})=>'<option value="'+esc(JSON.stringify([source.id,f.path]))+'">'+
      esc(groups.get(source.id))+' / '+esc(source.name)+' V'+esc(source.version)+' · '+esc(f.path)+' · '+esc(f.size)+' 字节 · '+
      esc(f.sha256.slice(0,12))+(files.length>1?' · '+esc(source.id.slice(0,8)):'')+'</option>').join('');
    return confirmForm(later?'预约处理已审附件':'使用本机工作区',later?
      '只在本机核对本项已审输入，复制所选文件一次，交你审核。服务退出后未开始的预约会在重启后补一次；失败不会自动重试。':
      '只复制一份已审核的指定附件，检查实际输出，再交你审核。不能输入命令、目录或外部路径。',
      summary+
      '<label>批准附件<select name="source" required>'+(files.length>1?'<option value="">请选择一份附件</option>':'')+list+'</select></label>'+field('输出文件名','name','',120)+
      (later?'<label>执行时间（浏览器当地时间）<input name="first" type="datetime-local" step="1" required></label>':''),
      later?'授权预约一次':'授权执行工具',async data=>{
        const [source_slot,source_path]=JSON.parse(data.get('source'));
        const tool={name:'copy_approved_file',source_slot,source_path,output_name:data.get('name'),skill_revision:skill};
        if(!later){await action('start_slot',p.id,w.id,w.version,{workspace_tool:{...tool,consent_revision:consent,inputs_sha256:w.tool_inputs_sha256}});return;}
        const first=new Date(data.get('first')).getTime()/1000;
        if(!Number.isSafeInteger(first))throw Error('请选择有效日期时间');
        const refs=Object.fromEntries(w.inputs.map(id=>{
          const s=p.slots.find(x=>x.id===id);
          return [id,{version:s.version,sha256:s.output.sha256}];
        }));
        await action('create_background_job',p.id,null,null,{client_id:rid,title:'预约附件 · '+w.title.slice(0,80),action:tool.name,
          first_at:first,repeat_minutes:0,copy:{tool,slot:w.id,revision:w.version,refs,consent_revision:consent}});
        return '#background';
      });
  }
}

async function handle(actionName, el) {
  if(['prepare-dispatch','adopt-dispatch'].includes(actionName)){
    const n=(global.global_dispatch??[]).find(note=>note.id===el.dataset.note);
    if(!n)return;
    if(actionName==='adopt-dispatch'&&n.proposal&&!n.proposal.result){
      const c=n.proposal, isNew=c.body.kind==='create';
      return confirmForm(isNew?'采用独立项目草案':'送交所选项目主管',
        isNew?'只建独立草案和各自主管入口。不会配置或启动模型，不会确认任何项目开工。':
          '只把此项目、此交付版本、此范围送入原正式改令清单；还需要独立确认，才会通知相关组。',
        dispatchCandidate(n,false),isNew?'确认创建草案':'确认交给主管',
        ()=>action('adopt_global_dispatch',null,c.id,null,{fingerprint:c.fingerprint}).then(()=>{}));
    }
    if(actionName==='prepare-dispatch'&&n.mode==='create'){
      return confirmForm('人工填写独立草案','这只生成预览，不创建项目。两个目标要各自成立。',
        field('项目一名称','name')+textarea('项目一目标','goal')+
        field('项目二名称（选填）','second').replace(' required','')+
        textarea('项目二目标（选填）','second_goal').replace(' required',''),
        '预览独立草案',fd=>{
          const projects=[{name:fd.get('name'),goal:fd.get('goal')}];
          if(fd.get('second')||fd.get('second_goal'))projects.push({name:fd.get('second'),goal:fd.get('second_goal')});
          return action('prepare_global_dispatch',null,n.id,null,{kind:'create',projects}).then(()=>{});
        });
    }
    if(actionName==='prepare-dispatch'&&n.mode==='revision'){
      const p=n.scope[0], slots=p.selectable_outputs??[];
      if(!slots.length)throw new Error('所选项目没有可以提出返工的已审交付');
      return confirmForm('人工拟改令','只在 '+p.name+' 里选择一个已批准版；不产生任何启动或返工。',
        '<label>已审核交付<select name="slot" required><option value="">按交付编号选择</option>'+
        slots.map(o=>'<option value="'+esc(o.id)+'">'+esc(o.name)+' · V'+o.version+' · '+esc(o.id)+'</option>').join('')+'</select></label>'+
        textarea('本次修改要求','reason',n.body),'预览改动影响',fd=>{
          const x=slots.find(o=>o.id===fd.get('slot'));
          if(!x)throw Error('请按交付编号选择');
          return action('prepare_global_dispatch',null,n.id,null,{kind:'revision',project_id:p.id,slot_id:x.id,version:x.version,reason:fd.get('reason')}).then(()=>{});
        });
    }
  }
  const r=route(), p=cache.get(r.pid), w=workItems(p).find(x=>x.id===r.id), run=w?.run;
  const project = (name,payload={})=>action(name,p.id,null,p.version,payload);
  const work = (name,payload={},entity=w.id,version=w.version)=>action(name,p.id,entity,version,payload);
  const retry = (name,payload={})=>w.exact?work(name+'_slot',{run_id:run.id,run_version:run.version,...payload}):work(name,payload,run.id,run.version);
  const ok = (title,desc,verb,fn)=>confirmForm(title,desc,'',verb,fn);

  if(actionName==='mark-review-source'&&p){
    const note=p.conversations.find(n=>n.id===el.dataset.note);
    if(!note)return;
    const old=Object.entries(p.requirement_feedback??{}).filter(([id,o])=>id!==note.id&&!o.excluded&&!o.transient);
    const correction='<label>更正哪条旧来源（选填）<select name="corrects"><option value="">不更正其他原话</option>'+
      old.map(([id,o])=>'<option value="'+esc(id)+'">'+esc(o.label)+' · '+esc(id.slice(0,12))+'</option>').join('')+'</select></label>';
    return confirmForm('确认回顾来源','只标你这条原话中的准确片段，不立刻写记忆。在同一条话里先说旧口径再更正时，只引用最终那段。',
      '<blockquote>'+esc(note.body)+'</blockquote>'+field('稳定事项标签','label','',80)+textarea('准确原文片段','excerpt','',500)+
      '<label>这条的方向<select name="direction"><option value="require">要求</option><option value="avoid">避免</option></select></label>'+
      '<label><input name="once" type="checkbox"> 只适用这一次（不会作为长期偏好）</label>'+correction+
      '<label><input type="checkbox" name="review_confirmed" required> 我确认可从这个准确片段做本机回顾</label>',
      '保存回顾来源',fd=>action('mark_requirement_source',p.id,note.id,null,{label:fd.get('label'),excerpt:fd.get('excerpt'),
        direction:fd.get('direction'),one_off:fd.has('once'),corrects:fd.get('corrects')||null,confirmed:fd.has('review_confirmed')}).then(()=>{}));
  }
  if(actionName==='clear-review-source'){
    return ok('清除此回顾来源','该原话片段不再用于生成候选及未来的记忆推荐，旧候选不能复活。原会话与已审历史保留。','确认清除回顾来源',
      ()=>action('clear_requirement_source',el.dataset.source,el.dataset.note,null,{confirmed:true}).then(()=>{}));
  }
  if(['adopt-requirement','ignore-requirement'].includes(actionName)){
    const x=(global.requirement_candidates??[]).find(v=>v.id===el.dataset.candidate);
    if(!x)return;
    if(actionName==='ignore-requirement')return ok('忽略候选','同一事项与方向在此范围内不会再次弹出。不会写入记忆。','确认忽略',
      ()=>action('ignore_requirement_candidate',x.anchor,x.id,null,{confirmed:true,fingerprint:x.fingerprint}).then(()=>{}));
    return confirmForm('采用为正式记忆','默认只留在来源项目。即使选为同类项目可推荐，新的工作简报也要你手动选用，不自动加入。',
      '<label>适用的项目类型（选填）<select name="topic">'+topicOptions()+'</select></label>'+
      textarea('同类适用边界（选填）','why','',800).replace(' required','')+
      '<label><input type="checkbox" name="adopt_confirmed" required> 我核对了两条以上真实证据和适用范围</label>',
      '确认采用记忆',fd=>action('adopt_requirement_candidate',x.anchor,x.id,null,{confirmed:fd.has('adopt_confirmed'),fingerprint:x.fingerprint,
        topic:fd.get('topic')||null,why:fd.get('topic')?fd.get('why'):null}).then(()=>{}));
  }

  if(actionName==='import-skill'&&p&&r.kind==='project'){
    return confirmForm('导入本机技能说明','正文和版本只保存于本项目。可选择电脑中的 UTF-8 文本，或粘贴正文；脚本、链接和 YAML 元数据都不会执行或解析。输入模型时只作为本机模型参考。',
      field('技能 ID','name','',48)+field('显示名称','title','',80)+field('版本','version','1.0',17)+
      '<label>说明文件（可选）<input type="file" name="skill_file" accept=".md,.txt,text/plain,text/markdown"></label>'+
      '<label>或粘贴说明正文<textarea name="body" maxlength="4000"></textarea></label>'+
      '<label class="talk-check"><input type="checkbox" name="check_copy">检查宿主的已审附件复制工具</label>'+
      '<label>所需工具版本（勾选时）<input type="number" name="copy_version" min="1" max="999" value="1"></label>',
      '保存技能说明',async fd=>{
        const file=fd.get('skill_file');
        let body=fd.get('body');
        if(file?.size){
          if(body.trim())throw Error('文件和粘贴说明请选择一种。');
          if(!/\.(md|txt)$/i.test(file.name)||file.size>12000)throw Error('只收取不超过 12 KiB 的 .md 或 .txt。');
          body=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer());
        }
        await action('import_local_skill',p.id,null,null,{name:fd.get('name'),version:fd.get('version'),title:fd.get('title'),body,
          requires:fd.get('check_copy')?[{tool:'copy_approved_file',version:Number(fd.get('copy_version'))}]:[]});
      });
  }
  if(['inspect-skill','enable-skill','disable-skill'].includes(actionName)&&p){
    const scope=el.dataset.node||null;
    const d=p.local_skills?.catalog.find(x=>x.name===el.dataset.skill&&x.version===el.dataset.version);
    if(!d)throw Error('当前项目没有该技能版本。');
    const ref={name:d.name,version:d.version};
    if(actionName==='inspect-skill'){
      const res=await action('inspect_local_skill',p.id,scope,null,ref);
      return confirmForm(d.title+' · '+d.version,'仅显示原始文本；不关闭或扩大任何权限。',pre(res.skill_detail.body)+
        '<p>固定 SHA-256 <code>'+esc(d.sha256)+'</code></p>','关闭',async()=>{});
    }
    const enabled=actionName==='enable-skill';
    const role=scope?'group:'+scope:'supervisor:'+p.id;
    const old=p.local_skills.choices.find(x=>x.role===role&&x.name===d.name);
    return ok((enabled?'启用 ':'停用 ')+d.title,
      enabled?'只改变此主管或分组。启用技能不会自动执行、安装依赖、启动项目或授权任何工具调用。':
        '之后派发的本机模型回合不再加载此说明，新工具调用会重新核对；不撤销已受理运行或通过的审批。',
      enabled?'确认启用':'确认停用',()=>action('set_role_skill',p.id,scope,old?.revision??0,{...ref,sha256:d.sha256,enabled}).then(()=>{}));
  }
  if((actionName==='record-work-style'||actionName==='record-cross-habit')&&p){
    const cross=actionName==='record-cross-habit';
    const notes=p.conversations.filter(n=>!n.scope&&n.purpose==='note'&&n.delivery_status==='received'&&!n.synthetic_requested);
    if(!notes.length)throw new Error('请先在本项目主管对话写下需要记录的要求');
    const source='<label>对应的本项目用户原话<select name="note" required><option value="">选择来源</option>'+notes.map(n=>
      '<option value="'+esc(n.id)+'">'+esc(n.body.slice(0,96))+'</option>').join('')+'</select></label>';
    const scope=cross?'<label>适用的项目类型<select name="topic" required>'+topicOptions()+'</select></label>'+
      textarea('为什么适合同类项目','why','',800)+'<label><input type="checkbox" name="confirmed" required> 我确认这个习惯可推荐到同类的其他项目</label>':'';
    return confirmForm(cross?'确认跨项目习惯':'记录本项目工作方式',cross?'必须选择真实原话和适用类型。以后只是建议，不能自动采用。':'仅本项目适用，不会出现在新项目。',
      source+textarea(cross?'跨项目习惯':'本项目工作方式','record','',1600)+
        textarea('准确引用片段（选填）','excerpt','',1000).replace(' required','')+scope+'<label>停止推荐日期（选填）<input name="expires" type="date"></label>',
      cross?'保存明确确认的习惯':'保存本项目工作方式',fd=>action('record_project_experience',p.id,null,null,{kind:cross?'cross_project_habit':'work_style',
        text:fd.get('record'),note:fd.get('note'),expires_on:fd.get('expires')||null,note_excerpt:fd.get('excerpt')||null,
        ...(cross?{topic:fd.get('topic'),why:fd.get('why'),confirmed:fd.has('confirmed')}:{})}).then(()=>{}));
  }
  if(actionName==='set-memory-topic'&&p?.status==='draft'){
    await project('set_project_memory_topic',{topic:$('#memory-topic').value||null});experiencePreview=null;drawAfterUpdate();return;
  }
  if(actionName==='revise-memory'||actionName==='clear-memory'||actionName==='revoke-experience'){
    const w=p?.project_experience?.find(x=>x.id===el.dataset.record)??(global.memory_center??[]).find(x=>x.id===el.dataset.record);
    if(!w)return;
    if(actionName==='revoke-experience')return ok('撤回经验推荐','以后不再建议采用。保留来源原话及已批准简报；草案不再带入。','确认撤回',
      ()=>action('revoke_project_experience',w.source_project,w.id,null,{sha256:w.sha256}).then(()=>{experiencePreview=null;}));
    if(actionName==='clear-memory')return ok('清除此来源的记忆','清除该引用的各版本，禁止从旧片段复建。如登记时标了准确原文，只从以后同对话的模型历史过滤该片段；原对话、同句其他内容、已审简报不删除。','确认清除记忆',
      ()=>action('clear_project_memory',w.source_project,w.id,null,{sha256:w.sha256,confirmed:true}).then(()=>{experiencePreview=null;}));
    const fields=textarea('修订正文','text',w.body.text,1600)+
      (w.kind==='retrospective'?textarea('下次怎么改','improvement',w.body.improvement,1600):'')+
      (w.kind==='cross_project_habit'?textarea('为什么适合同类项目','why',w.why,800):'')+
      '<label>停止推荐日期（选填）<input name="expires" type="date" value="'+esc(w.expires_on??'')+'"></label>';
    return confirmForm('修订成新版本','只更新今后的建议，保留第一次发生的来源和已批准的历史。不提升原适用范围。',fields,'保存新版本',fd=>
      action('revise_project_memory',w.source_project,w.id,null,{sha256:w.sha256,text:fd.get('text'),improvement:fd.get('improvement'),
        why:fd.get('why'),expires_on:fd.get('expires')||null}).then(()=>{experiencePreview=null;}));
  }
  if(actionName==='record-retro'&&p?.experience_closure){
    const failed=p.experience_closure.kind==='blocked';
    const candidates=workItems(p).filter(w=>w.exact&&(failed?w.run?.state==='diagnosed'&&w.run.stop_reason!=='dispatch_interrupted':w.status==='approved'&&w.board_evidence));
    if(!candidates.length)throw new Error(failed?'先确认旧进程退出并登记诊断；仅阻断不等于项目失败':'请先核对当前已审核的交付');
    const refs='<label>引用的结案证据<select name="slot" required><option value="">选交付和版本</option>'+candidates.map(w=>
      '<option value="'+esc(w.id)+'">'+esc(w.title)+' V'+esc(w.version)+'</option>').join('')+'</select></label>';
    return confirmForm('写项目复盘',failed?'确认这项尝试按失败复盘。只写复盘，不取消任何任务、也不把阻断设成全项目永久失败。':
      '系统会核对完成摘要、当前审核版本和实际运行。复盘不改结案结果。',
      refs+textarea(failed?'哪里失败了':'什么做对了','record','',1600)+textarea('下次怎么改','next','',1600),
      '保存项目复盘',fd=>action('record_project_experience',p.id,null,null,{kind:'retrospective',summary:p.experience_closure.id,
        outcome:failed?'failed':'completed',slot:fd.get('slot'),text:fd.get('record'),improvement:fd.get('next')}).then(()=>{}));
  }
  if(actionName==='preview-experience'&&p?.status==='draft'){
    const source=$('#experience-source').value;
    if(!source)throw new Error('先选一个来源项目');
    const answer=await action('preview_project_experience',p.id,null,p.version,{source_project:source});
    experiencePreview=answer.experience_preview;drawAfterUpdate();return;
  }
  if(actionName==='adopt-experience'&&p?.status==='draft'){
    const w=(p.memory_recommendations??[]).find(x=>x.id===el.dataset.record)??(experiencePreview?.target===p.id?experiencePreview.records.find(x=>x.id===el.dataset.record):null);
    if(!w)return;
    return confirmForm('采用到本项目简报','这是单次跨项目采用，仅新增本项目备注。不会替换现有目标、验收、已审核计划或源项目。',
      '<div class="plan-preview">'+experienceCopy(w)+'</div></div>','确认仅本项目采用',async()=>{
        await action('adopt_project_experience',p.id,w.id,p.version,
          {source_project:w.source_project,fingerprint:w.fingerprint});
        experiencePreview=null;
      });
  }

  if(actionName==='project-call-budget'&&p?.project_call_budget){
    const quota=p.project_call_budget;
    return confirmForm('设置项目模型调用额度','主管、项目里的搭档和所有分组共享。只计尝试次数，不是美元或 token；空白不限，0 表示禁止新调用。',
      '<label>项目累计调用上限（次）<input type="number" name="call_limit" min="0" max="10000" step="1" value="'+esc(quota.limit??'')+'"></label>',
      '保存项目额度',fd=>action('save_project_call_budget',p.id,null,quota.revision,
        {call_limit:fd.get('call_limit')===''?null:Number(fd.get('call_limit'))}).then(()=>{}));
  }
  if(actionName==='menu')return menu(!menuOpen,menuOpen);
  if(actionName==='close-menu')return menu(false,true);
  if(actionName==='close-dialog'){if(!working)dialog.close();return;}
  if(actionName==='refresh')return refresh();
  if(actionName==='new')return openNew(thought);
  if(actionName==='digest-create'||actionName==='requirement-create'){
    const review=actionName==='requirement-create';
    const rid=crypto.randomUUID();
    const projectChecks=global.projects.map(p=>'<label class="inline"><input name="digest_project" type="checkbox" value="'+esc(p.id)+'"> '+esc(p.name)+'</label>').join('');
    const fields=field(review?'计划名称':'汇总名称','title',review?'定期回顾需求':'项目简报',100)+'<fieldset><legend>纳入汇总的项目（选 1–10 个）</legend>'+projectChecks+'</fieldset>'+
      '<label>首次执行时间<input name="first" type="datetime-local" step="1" required></label>'+
      '<label>汇总时区（UTC 偏移）<input name="offset" type="text" value="'+zoneOffset(-new Date().getTimezoneOffset(),false)+'" placeholder="+08:00" required></label>'+
      '<label>执行周期<select name="digest_every"><option value="0">一次</option><option value="1440">每天</option>'+
      '<option value="10080">每周</option><option value="custom">自定义分钟</option></select></label>'+
      '<label data-digest-interval hidden>间隔（分钟）<input name="interval" type="number" min="1" max="43200" value="30" disabled></label>'+
      '<label>回看时间窗（小时）<input name="lookback" type="number" min="1" max="720" value="24" required></label>'+
      (review?'<label>来源不得早于（选填，按填写的时区）<input name="not_before" type="datetime-local" step="1"></label>'+
        '<label><input type="checkbox" name="confirm_scope" required> 我允许只回顾这些项目已手动确认的来源</label>':'');
    confirmForm(review?'启用需求回顾':'新建项目汇总',review?'只读你手动标记的原话和已批准改令。没有外部模型、长期写入或自动采用。时区使用固定 UTC 偏移。':'只读所选项目的进度、已发布摘要和事件；不读聊天，不采集个人偏好，不发消息，不调用模型。时区使用固定 UTC 偏移，不随夏令时变化。',fields,
      review?'保存需求回顾计划':'保存汇总计划',fd=>{
        const raw=fd.get('offset');
        const match=raw.match(/^([+-])(\d\d):([0-5]\d)$/);
        if(!match)throw Error('请按 +08:00 或 -05:00 格式填写 UTC 偏移');
        const offset=(match[1]==='-'?-1:1)*(Number(match[2])*60+Number(match[3]));
        if(offset< -720 || offset>840)throw Error('UTC 偏移范围为 -12:00 到 +14:00');
        const ids=fd.getAll('digest_project');
        if(!ids.length || ids.length>10)throw Error('请选择 1–10 个项目');
        const local=fd.get('first');const first=Date.parse(local+'Z')/1000-offset*60;
        if(!Number.isSafeInteger(first))throw Error('请选择有效日期时间');
        return action('create_background_job',ids[0],null,null,{client_id:rid,title:fd.get('title'),action:review?'requirement_review':'project_digest',
          first_at:first,repeat_minutes:Number(fd.get('digest_every')==='custom'?fd.get('interval'):fd.get('digest_every')),
          digest:{project_ids:ids,offset_minutes:offset,lookback_minutes:Number(fd.get('lookback'))*60,...(review?{approved_sources_only:fd.has('confirm_scope'),
            not_before:fd.get('not_before')?Date.parse(fd.get('not_before')+'Z')/1000-offset*60:0}:{})}}).then(()=>{});
      });
    const m=$('select[name=digest_every]',dialog),box=$('[data-digest-interval]',dialog);
    m.addEventListener('change',()=>{box.hidden=m.value!=='custom';$('input',box).disabled=box.hidden;});
    return;
  }
  if(actionName==='digest-run'){
    const job=(global.background_jobs??[]).find(j=>j.id===el.dataset.job);
    if(!job)return;
    const rid=crypto.randomUUID();
    return ok(job.action==='requirement_review'?'立即回顾需求':'立即生成汇总','只运行一次，不改下一个周期，也不会恢复暂停的计划。','立即生成',
      ()=>action('run_background_job_now',job.project,job.id,null,{client_id:rid}).then(()=>{}));
  }
  if(actionName==='background-create'){
    const rid=crypto.randomUUID();
    const options='<option value="">选择一个项目</option>'+global.projects.map(p=>'<option value="'+esc(p.id)+'">'+esc(p.name)+'</option>').join('');
    const fields=field('任务名称','title','',100)+'<label>关联项目<select name="project" required>'+options+'</select></label>'+
      '<label>执行动作<select name="job_action"><option value="project_progress">检查项目交付进度</option><option value="approval_backlog">检查待审与阻断</option></select></label>'+
      '<label>计划类型<select name="schedule_mode"><option value="once">一次</option><option value="repeat">循环（固定分钟）</option></select></label>'+
      '<label>首次执行时间<input name="first" type="datetime-local" step="1" required></label>'+
      '<label data-background-interval hidden>间隔（分钟）<input name="interval" type="number" min="1" max="43200" value="30" disabled></label>';
    confirmForm('新建后台任务','时间以浏览器时区选择。只做项目只读检查，不调用模型或渠道，不运行自由命令。',fields,
      '保存计划',fd=>{
        const first=new Date(fd.get('first')).getTime()/1000;
        if(!Number.isSafeInteger(first))throw Error('请选择有效日期时间');
        return action('create_background_job',fd.get('project'),null,null,{client_id:rid,title:fd.get('title'),action:fd.get('job_action'),
          first_at:first,repeat_minutes:fd.get('schedule_mode')==='repeat'?Number(fd.get('interval')):0}).then(()=>{});
      });
    const m=$('select[name=schedule_mode]',dialog),box=$('[data-background-interval]',dialog);
    m.addEventListener('change',()=>{box.hidden=m.value!=='repeat';$('input',box).disabled=box.hidden;});
    return;
  }
  if(['background-pause','background-resume','background-cancel'].includes(actionName)){
    const job=(global.background_jobs??[]).find(x=>x.id===el.dataset.job);
    if(!job)return;
    const op=actionName.split('-')[1];
    const [title,msg]={
      pause:['暂停任务','暂停后不派发新的周期。已经认领的只读检查可以完成；历史保留。'],
      resume:['恢复任务','循环在未来最近一轮继续，不补暂停期间；未执行过的过期一次性任务恢复后执行一次。'],
      cancel:['取消任务','永久停止后续计划，已认领的只读检查可以完成；保留执行历史。']
    }[op];
    const toolMsg={pause:'暂停这次预约，保留授权。若已经认领，请核对交付记录。',resume:'恢复后会重新检查原授权与输入。若已过期，将尽快执行一次。',cancel:'取消这次预约，不再派发。需要处理时须重新授权。'};
    return ok(title,job.copy?toolMsg[op]:msg,'确认'+title,()=>action(op+'_background_job',job.project,job.id,job.revision,{}).then(()=>{}));
  }

  if(actionName==='intake-draft'){
    const entry=(global.workspace_intake??[]).find(n=>n.id===el.dataset.note);
    if(!entry||entry.status!=='received')return;
    return confirmForm('从搭档留言建草案','原话作为项目目标；下面的名称由你填写。草案不会启动任务，也不代表模型已经规划。',
      (!global.profile?field('给搭档起个名字','partner','',80):'')+field('项目名称','name'),'保存未开工草案',async fd=>{
        if(!global.profile)await action('save_profile',null,null,null,{display_name:fd.get('partner'),provider:'local',model:'builtin'});
        const x=await action('create_intake_draft',null,entry.id,null,{name:fd.get('name')});
        return path('project',x.project.id);
      });
  }
  if(actionName==='drawer-open'&&p){
    drawerState={pid:p.id,scope:r.kind==='group'?r.id:'supervisor'};
    drawDrawer();
    $('#conversation-scope').focus();
    return;
  }
  if(actionName==='drawer-close'){
    drawerState=null;drawDrawer();$('[data-act="drawer-open"]')?.focus();return;
  }
  if(actionName==='publish-summary'&&p){
    const rid=crypto.randomUUID();
    const options='<label>整体状态<select name="kind" required><option value="progress">进行中</option><option value="blocked">阻断</option><option value="completed">业务已完成</option><option value="verification_completed">仅核验已完成</option></select></label>';
    return confirmForm('发布主管摘要','只发布方向、整体进度或重大阻断，不同步底层日志。标记已完成必须有全部交付证据及人工审核。',
      options+textarea('给总览的摘要','summary','',2000),'发布摘要',
      data=>action('publish_supervisor_summary',p.id,null,null,{kind:data.get('kind'),message:data.get('summary'),request_id:rid}).then(()=>{}));
  }
  if(actionName==='workspace-text-consent'){
    const t=global.workspace_text_consent;
    if(!t)return;
    return ok(t.enabled?'关闭本机正文归档':'启用本机正文归档',t.enabled?
      '关闭后不再接收新归档。已受理的运行不会自动取消，已审核文件仍可下载。':
      '只将已审业务正文原样保存为本机文本。还需启用目标分组技能，并在每次执行前确认。不会调用模型或自动对外发布。',
      t.enabled?'关闭正文归档':'确认启用归档',
      ()=>action('save_workspace_tool_consent',null,null,t.revision,{tool:'archive_approved_text',enabled:!t.enabled}).then(()=>{}));
  }
  if(actionName==='workspace-tool-consent'){
    const t=global.workspace_tool_consent;
    if(!t)return;
    return t.enabled?
      ok('关闭本机附件工具','旧窗口、未执行的预约和中断接手授权都将失效，重新开启也不会恢复。已受理的运行不会自动取消，已审核文件仍可下载。','确认关闭工具',
        ()=>action('save_workspace_tool_consent',null,null,t.revision,{enabled:false}).then(()=>{})):
      ok('启用本机附件工具','仅允许复制你明确选中的已审核附件。每次还要选择文件并授权；工具不能执行命令、访问主机其他目录或联网。','确认启用工具',
        ()=>action('save_workspace_tool_consent',null,null,t.revision,{enabled:true}).then(()=>{}));
  }
  if(actionName==='role-model'){
    const kind=el.dataset.role, group=el.dataset.node;
    const binding=(kind==='partner'?global.partner_model:kind==='supervisor'?p?.supervisor_model:p?.group_models?.[group])??{};
    const label=kind==='partner'?'搭档':kind==='supervisor'?'主管':p?.nodes.find(n=>n.id===group)?.title;
    const projectId=kind==='partner'?null:p?.id, owner=kind==='group'?group:null;
    const limit=(name,k,value,max)=>'<label>'+esc(name)+'<input type="number" name="'+k+'" min="1" max="'+max+'" required value="'+esc(value)+'"></label>';
    const enabled=global.model_routes?.external_enabled===true;
    const selected=binding.provider??'loopback';
    const routeField='<label>供应商<select name="provider">'+[['loopback','本机 OpenAI-compatible'],['openai','OpenAI · Responses'],['deepseek','DeepSeek · Chat Completions']].map(([id,display])=>
      '<option value="'+id+'"'+(selected===id?' selected':'')+(!enabled&&id!=='loopback'?' disabled':'')+'>'+display+'</option>').join('')+'</select></label>';
    const fields=routeField+'<div data-model-loopback>'+field('本机服务地址','base',binding.base_url??'',150)+
      field('本机密钥的环境变量名（选填）','local_credential_env',selected==='loopback'?binding.credential_env??'':'',94).replace(' required','')+
      '<p class="talk-local">需要认证时只填变量名，例如 STUDIO_LOCAL_MODEL_1234_AGENT_KEY；数字要与地址端口相同。变量值由启动进程从环境读取，不在这里粘贴。</p></div>'+
      '<div data-model-cloud>'+field('密钥的环境变量名称（不是密钥）','credential_env',selected==='loopback'?'':binding.credential_env??'',94)+
      '<label><input type="checkbox" name="allow_external"> 允许本角色把明确范围内的内容发给所选供应商，可能产生费用</label></div>'+
      field('模型名称','model',binding.model??'',150)+limit('单次请求输出上限（token）','max_tokens',binding.max_tokens??512,4096)+
      limit('此角色累计调用上限（次）','request_limit',binding.request_limit??50,10000);
    confirmForm('模型设置 · '+label,(enabled?'保存不发请求；选择外部模型后，这个角色产生的新调用可能收费。':'外部路线未启用。若无相容服务可取消，先用本机收件。')+
      ' 本机仅连接 http://127.0.0.1:端口/v1 或 localhost（固定转为 127.0.0.1）；只有配置引用才带认证。保存不发请求；可另行检查模型清单。',fields,'保存角色模型',fd=>{
        const provider=fd.get('provider');
        const settings={provider,model:fd.get('model'),max_tokens:Number(fd.get('max_tokens')),request_limit:Number(fd.get('request_limit'))};
        if(provider==='loopback')Object.assign(settings,{base_url:fd.get('base'),credential_env:fd.get('local_credential_env').trim()||null});
        else Object.assign(settings,{credential_env:fd.get('credential_env'),allow_external:fd.has('allow_external')});
        return action('save_role_model',projectId,owner,binding.revision??0,settings).then(()=>{});
      });
    const picker=$('select[name="provider"]',dialog);
    const sync=()=>{
      for(const [box,hide] of [[$('[data-model-loopback]',dialog),picker.value!=='loopback'],[$('[data-model-cloud]',dialog),picker.value==='loopback']]){
        box.hidden=hide;box.querySelectorAll('input').forEach(x=>{x.disabled=hide;});
      }
    };
    picker.addEventListener('change',sync);sync();return;
  }
  if(actionName==='probe-local-role'){
    const kind=el.dataset.role, group=el.dataset.node;
    const binding=kind==='partner'?global.partner_model:kind==='supervisor'?p?.supervisor_model:p?.group_models?.[group];
    if(!binding?.model||binding.provider&&binding.provider!=='loopback')return;
    el.disabled=true;
    try{
      const data=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':global.csrf??''},body:JSON.stringify({
        action:'probe_local_role_model',project_id:kind==='partner'?null:p.id,entity_id:kind==='group'?group:null,expected_version:binding.revision,payload:{}
      })}).then(responseOf);
      const messages={models_paused:'离线模式下不会连接模型。要检查本机清单，请先用允许本机模型的前台启动。',model_listed:'本机服务可达，模型已列出；未发推理请求',model_not_listed:'本机服务可达，但模型不在清单中。检查完整模型名称。',
        missing_or_invalid_credential:'本机进程未读到有效的环境变量；未发送',authentication_or_access:'本机服务拒绝认证或权限（检查令牌和端口）',
        dns_resolution_failed_not_sent:'无法解析模型服务地址，未发送请求',redirect_refused:'本机服务要求跳转；认证不会发给跳转目标',transport_outcome_unknown_no_auto_retry:'本机服务不可达或未响应',
        probe_busy:'正在检查另一个本机模型',binding_changed:'检查期间配置已变化，请重新检查',invalid_model_list:'本机服务没有返回兼容模型清单'};
      toast(messages[data.local_model_probe?.status]??'无法确认本机模型清单；没有发推理请求。');
    }finally{el.disabled=false;}
    return;
  }
  if(actionName==='disable-role'){
    const kind=el.dataset.role, group=el.dataset.node, binding=kind==='partner'?global.partner_model:kind==='supervisor'?p.supervisor_model:p.group_models[group];
    return ok('关闭模型路线','新留言只做本机收件。已派发的调用不等于取消，可单独停止。历史用量保留。','确认关闭',
      ()=>action('save_role_model',kind==='partner'?null:p.id,kind==='group'?group:null,binding.revision,{model:null}).then(()=>{}));
  }
  if(actionName==='interrupt-supervisor')return sendSupervisorTurn('interrupt_supervisor_turn',el.dataset.project,el.dataset.note,{}).then(()=>{
    toast('已登记打断；主管仍可收到你的新留言');void refresh(true);
  });
  if(actionName==='cancel-model')return ok('停止这次模型调用','停止本机等待和成果接收。不保证本机模型服务已停止，未返回的用量仍显示未知。','停止本机调用',
    ()=>action('cancel_role_call',el.dataset.project||null,el.dataset.note,null).then(()=>{}));
  if(actionName==='profile')return confirmForm('本机称呼','只保存在这个工作区，和模型账号、记忆授权无关。',
    field('怎么称呼你（选填）','owner',global.profile?.owner_name??'',80).replace(' required','')+
    field('显示名称','name',global.profile?.display_name??'',80),'保存',fd=>action('save_profile',null,null,null,
      {owner_name:fd.get('owner')||null,display_name:fd.get('name'),provider:'local',model:'builtin'}).then(()=>{}));
  if(actionName==='add-node')return confirmForm('新增计划分组','按当前项目定名字。每个分组可有一个或多个可审核的交付项。',field('分组名称','title','',240)+(!Array.isArray(p.slots)?deps(workItems(p)):''),'新增',fd=>project('add_node',{title:fd.get('title'),dependencies:fd.getAll('input')}).then(()=>{}));
  if(actionName==='add-slot'){
    const n=p.nodes.find(x=>x.id===el.dataset.node);
    if(!n)return;
    const recovery=el.dataset.recovery==='true';
    const fields=contractOptions();
    return confirmForm(recovery?'补齐旧版空分组':'添加交付项','先约定实际要交付什么和验收标准；依赖未通过审核前不会开始。',
      field('交付项名称','name','',120)+fields+textarea('验收标准','acceptance','',1200)+deps(workItems(p).filter(x=>x.exact)),
      '保存交付项',fd=>action('add_slot',p.id,n.id,n.version,{name:fd.get('name'),inputs:fd.getAll('input'),
        delivery_kind:fd.get('delivery_kind'),acceptance:fd.get('acceptance'),required:!fd.has('optional'),recover_empty:recovery}).then(()=>{}));
  }
  if(actionName==='rename-group'||actionName==='remove-group'){
    const n=p.nodes.find(x=>x.id===el.dataset.node);if(!n)return;
    const groupAction=(name,payload={})=>action(name,p.id,n.id,p.version,payload).then(()=>{});
    if(actionName==='rename-group')return confirmForm('更改分组名称','只改显示名称；分组 ID、交付项及已有记录不变。',
      field('分组名称','title',n.title,240),'保存名称',fd=>groupAction('rename_draft_group',{title:fd.get('title')}));
    return ok('移除计划分组','移除「'+n.title+'」以及没有依赖、引用或记录的草稿交付项。已有留言或其它组引用时，系统会拒绝移除。',
      '确认移除',()=>groupAction('remove_draft_group'));
  }
  if(actionName==='edit-draft-goal'&&p?.draft_plan)return confirmForm('调整项目目标','这是人工写入草案，不会改动搭档或主管原话，也不会开工。',
    textarea('计划目标','goal',p.goal,5000)+draftReason(p),'保存目标',fd=>project('edit_draft_goal',
      {goal:fd.get('goal'),reason:fd.get('reason'),note:fd.get('note')||null}).then(()=>{}));
  if(actionName==='edit-draft-slot'&&p?.draft_plan){
    const item=workItems(p).find(x=>x.id===el.dataset.slot&&x.exact);if(!item)return;
    return confirmForm('编辑交付约定','只修改未开工草案。已审批的项目不能走此入口。',
      field('交付项名称','name',item.title,120)+contractOptions(item)+textarea('验收标准','acceptance',item.acceptance??'',1200)+
      deps(workItems(p).filter(x=>x.exact&&x.id!==item.id),item.inputs)+draftReason(p),'保存交付约定',
      fd=>action('edit_draft_slot',p.id,item.id,p.version,{name:fd.get('name'),inputs:fd.getAll('input'),
        delivery_kind:fd.get('delivery_kind'),acceptance:fd.get('acceptance'),required:!fd.has('optional'),
        reason:fd.get('reason'),note:fd.get('note')||null}).then(()=>{}));
  }
  if(actionName==='request-plan-candidate'&&p?.draft_plan&&p.supervisor_model?.model){
    const form=$('#talk-form',main);if(!form||working)return;
    return sendNote(form,el,p.goal);
  }
  if(actionName==='review-plan-candidate'&&p?.draft_plan){
    const source=p.conversations.find(n=>n.id===el.dataset.note);
    const c=p.plan_candidates?.[el.dataset.note];
    if(!source||c?.status!=='ready')return;
    return confirmForm('审阅计划建议','只更新这个项目的草案，不启动工作、不替你批准。你还能逐项手工改。',
      planDifference(c,source),'采用为新草案',async()=>{
        await action('adopt_plan_candidate',p.id,source.id,p.version,{fingerprint:c.fingerprint});
        return path('stages',p.id);
      });
  }
  if(actionName==='start-project')return confirmForm('确认计划并开工','请检查这一版的目标、分组、每项验收要求和依赖。只有你确认才会开工；不会自动派发交付进程。',
    planPreview(p.draft_plan?.body),
    '确认分组并开工',()=>project('start_project',p.draft_plan?{plan_sha256:p.draft_plan.sha256}:{}).then(()=>{}));
  if(actionName==='submit-reallocation'){
    const n=p.conversations.find(x=>x.id===el.dataset.note&&x.scope==null);
    if(!n)return;
    return sendSupervisorTurn('submit_reallocation',p.id,n.id,{client_id:'edit-'+n.id},n.target_revision).then(()=>{
      toast('正式改令已收到，仍未执行');void refresh(true);
    });
  }
  if(actionName==='confirm-reallocation'){
    const c=p.reallocation_commands?.find(x=>x.id===el.dataset.change);
    if(!c||c.state!=='awaiting_confirmation')return;
    const names=c.group_ids.map(id=>p.nodes.find(n=>n.id===id)?.title??id).join('、');
    return ok('确认正式改令','仅向以下分组重新分配：'+names+'。此确认不会启动模型或代替新稿审核。','确认重新分配',()=>
      sendSupervisorTurn('confirm_reallocation',p.id,c.id,{fingerprint:c.fingerprint},c.version).then(()=>{
        toast('确认已收到，正在向相关组重新分配');void refresh(true);
      }));
  }
  if(actionName==='proposal-note'){
    const note=p.conversations.find(n=>n.id===el.dataset.note&&(n.scope??null)===(el.closest('.scope-thread')?.dataset.scope||null));
    if(!note)return;
    return ok('预览这条改令','预览只展示受影响范围，不执行、不改已有成果。','生成影响预览',()=>action('proposal_from_note',p.id,note.id,null).then(()=>{}));
  }
  if(actionName==='approve-change'){
    const c=p.pending_changes.find(x=>x.id===el.dataset.change);
    if(c)return ok('批准返工范围','只有列为需要返工的当前成果会升级版本。','批准返工范围',()=>action('approve_change',p.id,c.id,null,{fingerprint:c.fingerprint}).then(()=>{}));
  }
  if(actionName==='redirect-legacy')return ok('改用本机收件','旧模拟路线已关闭。确认后只把原文提交本机只读收件，不调用外部模型。',
    '同意改用本机',()=>action('redirect_legacy_note',p.id,el.dataset.note,null,{mode:'local_receipt'}).then(()=>{}));
  if(actionName==='add-creative')return confirmForm('登记判断待办','确认为必需时，未处置将阻断结项。',
    textarea('需要判断什么','decision','',1200)+'<label><input type="checkbox" name="optional"> 只是选做</label>',
    '登记待办',fd=>action('request_creative_judgment',p.id,el.dataset.change,null,
      {group_id:el.dataset.group,decision:fd.get('decision'),required:!fd.has('optional')}).then(()=>{}));
  if(actionName==='resolve-creative')return logReason('登记人工判断','请记录实际人工决定。不把本地脚本当作创意产物。','确认人工决定',
    rationale=>action('resolve_creative_judgment',p.id,el.dataset.change,null,{group_id:el.dataset.group,rationale}).then(()=>{}));
  if(actionName==='set-audience'&&p){
    const item=workItems(p).find(v=>v.id===el.dataset.slot);
    const state=p.release_audience?.[item?.id];
    if(!state)throw Error('请先完成当前版业务审核，再单独设置范围');
    return confirmForm('设置本版交付范围','只设置此项、这个已审核版本；新版本默认项目内部。单件核对仍留本机。',
      '<p><strong>'+esc(item.title)+'</strong> · V'+item.version+' · 已审 SHA-256 <code>'+esc(state.approval_sha256)+'</code></p>'+
      '<label>交付范围<select name="audience"><option value="internal"'+(state.audience==='internal'?' selected':'')+'>项目内部</option>'+
      '<option value="external"'+(state.audience==='external'?' selected':'')+'>对外交付</option></select></label>',
      '保存此版范围',data=>action('set_delivery_audience',p.id,item.id,item.version,{audience:data.get('audience'),
       audience_revision:state.revision,approval_sha256:state.approval_sha256,approval_run:state.approval_run}).then(()=>{}));
  }
  if(actionName==='download-project'&&p)return downloadDelivery(p);
  if(actionName==='download-confirmed-release'&&p){
    const prior=p.confirmed_releases?.find(x=>x.id===el.dataset.release);
    if(!prior)throw new Error('找不到已有的发布证据，请刷新。');
    const response=await action('prepare_delivery_export',p.id,null,null,{mode:'project',preview_id:prior.id,
      fingerprint:prior.fingerprint,confirmed:true,stream:true});
    return downloadBytes(response.export);
  }
  if(actionName==='preview-external-package'&&p){
    const here=location.hash;
    const data=await action('preview_delivery_export',p.id,null,null,{});
    if(here!==location.hash)return;
    const v=data.release_preview;
    const rows=v.plan.slots.map(s=>'<li><strong>'+esc(s.title)+'</strong> · V'+s.version+' · 审批指纹 <code>'+
      esc(s.approval_sha256)+'</code>'+releaseFiles(s.files)+'</li>').join('');
    return confirmForm('确认对外交付清单','下面列出的当前已审、明确设为对外的版本才会进入 ZIP；内部和待审的不打包。下载仅保存本机，不发送。',
      '<ol class="release-list">'+rows+'</ol>','确认清单并下载',async()=>{
        const r=await action('prepare_delivery_export',p.id,null,null,{mode:'project',
          preview_id:v.id,fingerprint:v.fingerprint,confirmed:true,stream:true});
        await downloadBytes(r.export);
      });
  }
  if(!w)return;
  if(actionName==='prepare-diagnostic'){
    const sources=p.diagnostic_sources?.[w.id]??[];
    const options=sources.map(x=>'<option value="'+esc(x.run)+'">V'+esc(x.revision)+' · '+esc(x.hash.slice(0,16))+'</option>').join('');
    return confirmForm('选择已审核的正式运行','这里只查看曾通过人工审核的运行；未通过的现在不能选。',
      '<label>来源版本与指纹<select name="source">'+options+'</select></label>','核对这版批准输入',async fd=>{
        const selected=sources.find(x=>x.run===fd.get('source'));
        const answer=await work('preview_node_diagnostic',{source_run:selected.run},w.id,selected.revision);
        diagnosticReview={pid:p.id,slot:w.id,preview:answer.diagnostic_preview};
      });
  }
  if(actionName==='dismiss-diagnostic'){diagnosticReview=null;return drawAfterUpdate();}
  if(actionName==='start-diagnostic'&&diagnosticReview?.pid===p.id&&diagnosticReview?.slot===w.id){
    const snapshot=diagnosticReview.preview;
    return ok('运行隔离诊断','使用上面已核对的批准输入；只产生临时记录，不当作交付。','开始临时核验',async()=>{
      await work('start_node_diagnostic',{source_run:snapshot.snapshot.run,fingerprint:snapshot.fingerprint},w.id,snapshot.snapshot.revision);
      diagnosticReview=null;
    });
  }
  if(['workspace-text','workspace-copy','schedule-copy','request-model-draft'].includes(actionName))return openDeliveryForm(actionName,p.id,w);
  if(actionName==='download-draft')return downloadDelivery(p,w,false,'draft');
  if(actionName==='download-artifact'||actionName==='copy-artifact')return downloadDelivery(p,w,actionName==='copy-artifact');
  if(actionName==='revalidate-legacy')return logReason('复核旧版审批','人工核对旧稿，再复算它和原输入的批准指纹。不自动放行。','确认人工复核',
    rationale=>work('revalidate_legacy_slot',{run_id:run.id,sha256:w.output.sha256,rationale}).then(()=>{}));
  if(actionName==='cancel-model-draft')return ok('停止初稿请求','停止本机接收，本次不会送审。模型服务是否停止仍未知。','确认停止初稿',
    ()=>work('cancel_model_draft',{call_id:w.model_request.call_id}).then(()=>{}));
  if(actionName==='start-work'){
    if(w.delivery_kind==='business'){
      let batch=crypto.randomUUID().replaceAll('-',''),cancel=new AbortController();
      const query=()=>new URLSearchParams({project:p.id,slot:w.id,version:String(w.version),batch});
      const headers={'Content-Type':'application/octet-stream','X-CSRF-Token':global.csrf??''};
      confirmForm('提交实际业务成品','文件内容只存本机。日后若授权模型参考，上游原文会发送全文，附件只发清单。对外打包仍需另行确认。',
        textarea('实际成品原文','artifact_text','',12000).replace(' required','')+
        '<label>选择成品文件（最多 6 个，每个 8 MiB，合计 24 MiB）<input name="files" type="file" multiple></label>'+
        '<p class="upload-progress" role="status"></p>',
        '提交成品',async fd=>{
          const text=fd.get('artifact_text'),files=fd.getAll('files').filter(f=>f.name);
          if(!files.length){await work('start_slot',{artifact_text:text});return;}
          if(text)throw new Error('原文和文件请选择一种');
          if(files.length>6||files.some(f=>!f.size||f.size>8*1024*1024)||files.reduce((n,f)=>n+f.size,0)>24*1024*1024)
            throw new Error('最多 6 个非空文件，每个 8 MiB，合计 24 MiB');
          const progress=$('.upload-progress',dialog),attempt=cancel,attemptBatch=batch;
          for(const [index,f] of files.entries()){
            progress.textContent='正在上传 '+(index+1)+' / '+files.length+'：'+f.name;
            const field=query();field.set('name',f.name);
            await fetch('/api/attachment/upload?'+field,{method:'POST',headers,body:f,signal:attempt.signal}).then(responseOf);
          }
          if(attempt.signal.aborted)throw new Error('上传已取消');
          progress.textContent='已上传，正在登记同版交付';
          await work('start_slot',{artifact_upload:{batch:attemptBatch,files:files.map(f=>f.name)}});
        });
      dialog.addEventListener('close',()=>{
        cancel.abort();
        // The batch no longer affects a committed dispatch. Always release its temporary lease.
        fetch('/api/attachment/cancel?'+query(),{method:'POST',headers,keepalive:true}).catch(()=>{});
      },{once:true});
      $('input[type="file"]',dialog).addEventListener('change',()=>{
        cancel.abort();
        fetch('/api/attachment/cancel?'+query(),{method:'POST',headers}).catch(()=>{});
        batch=crypto.randomUUID().replaceAll('-','');cancel=new AbortController();
      });
      return;
    }
    return action(w.exact?'start_slot':'start_run',p.id,w.id,w.version).then(drawAfterUpdate);
  }
  if(actionName==='approve')return ok('确认通过','本次通过会解锁等待这个成果的下游工作。','确认通过',()=>work(w.exact?'review_slot':'review',w.exact?{sha256:w.output.sha256,run_id:run.id}:{decision:'approve'}).then(()=>{}));
  if(actionName==='return')return logReason('退回并说明','本稿与指纹留档，不会批准或解锁下游。改后提交新版本再审核。','确认退回',
    reason=>work(w.exact?'return_slot':'review',w.exact?{reason,run_id:run.id,attempt:w.attempt,sha256:w.output.sha256}:{decision:'return',reason}).then(()=>{}));
  if(actionName==='diagnose'){
    if(!w.exact)return logReason('登记中断原因','系统已核验旧进程退出。','登记原因',reason=>retry('diagnose',{reason}).then(()=>{}));
    const fields=cardFields.map(([key,label])=>textarea(label,key,'',1200).replace(' required','')).join('');
    return confirmForm('填写接手交接单',(run.stop_reason==='dispatch_interrupted'?'派发依据':'退出证据')+'、原批准输入和可核对的旧稿由系统填写；其余可留空，留空会标成未记录。',
      textarea('诊断原因','reason',run.cause??'')+fields,'保存交接单',fd=>retry('diagnose',{
        reason:fd.get('reason'),card:Object.fromEntries(cardFields.map(([key])=>[key,fd.get(key)]))
      }).then(()=>{}));
  }
  if(actionName==='recheck-archive'){
    const card=p.handoff_cards?.[run.id];
    if(!card||!w.archive_grant_expired)throw Error('授权状态已变，请刷新');
    return ok('重新核对归档','保留旧诊断、交接单和上游审批，只给此归档项开一个空白新版本。不运行工具，不继承授权。',
      '退回核对',()=>retry('recheck_archive',{card_sha256:card.sha256}).then(()=>{}));
  }
  if(actionName==='handoff'){
    const card=p.handoff_cards?.[run.id];
    return ok('确认接手',w.exact?'已核对本单才启动新进程。沿用同一交付版本、原审核输入和留存交接单。':
      '只接手当前交付。','确认接手',()=>retry('handoff',card?{card_sha256:card.sha256}:{}).then(()=>{}));
  }
  if(actionName==='propose')return logReason('预览返工范围','先分析受影响的交付项，不改已审核的内容。','生成影响预览',reason=>work('propose_change',{reason}).then(()=>{}));

}
document.addEventListener('click',event=>{
  const skip=event.target.closest('.skip');
  if(skip){event.preventDefault();main.focus();return;}
  const el=event.target.closest('[data-act]');
  if(el&&!el.disabled){if(working&&!['close-menu','interrupt-supervisor','submit-reallocation','confirm-reallocation'].includes(el.dataset.act))return;Promise.resolve().then(()=>handle(el.dataset.act,el)).catch(e=>{toast(e.message);refresh(true);});}
});
document.addEventListener('input',event=>{if(event.target.matches('#composer textarea'))thought=event.target.value;});
document.addEventListener('input',persistDraft);
document.addEventListener('change',persistDraft);
document.addEventListener('change',event=>{
  if(event.target.id==='conversation-scope'&&drawerState){
    drawerState.scope=event.target.value;drawDrawer();$('#conversation-scope').focus();
  }
});
document.addEventListener('submit',event=>{
  if(event.target.id==='composer'){event.preventDefault();openNew(thought);}
  if(event.target.id==='intake-form'){event.preventDefault();sendIntake(event.target);}
  if(event.target.id==='dispatch-form'){event.preventDefault();void submitDispatch(event.target);return;}
  if(event.target.matches('.talk-composer')){event.preventDefault();sendNote(event.target,event.submitter);}
});
document.addEventListener('keydown',event=>{
  if(event.key==='Escape'&&menuOpen){event.preventDefault();menu(false,true);}
  else if(event.key==='Escape'&&drawerState&&!dialog.open){event.preventDefault();drawerState=null;drawDrawer();$('[data-act="drawer-open"]')?.focus();}
});
dialog.addEventListener('cancel',event=>{if(working)event.preventDefault();});
addEventListener('hashchange',event=>{
  const from=event.oldURL?new URL(event.oldURL).hash:'',r=route();
  if(!history.state?.inboxOrigin&&['work','links'].includes(r.kind)&&[path('inbox'),path('inbox',r.pid)].includes(from))
    history.replaceState({...history.state,inboxOrigin:from},'');
  menu(false);if(drawerState&&drawerState.pid!==route().pid)drawerState=null;drawDrawer();render();window.scrollTo(0,0);main.focus({preventScroll:true});if(['stages','memory'].includes(route().kind))refresh(true);});
mobile.addEventListener('change',()=>menu(false));

const talkDrafts = new Map();
const pendingNoteSends = new Map();
const scopeKey = (p,n) => p+':'+(n??'project');
function projectNav(p, active) {
  return '<nav class="project-tabs" aria-label="项目内导航">'+[['project','主管对话'],['ops','组运行'],['links','跨组衔接'],['stages','项目计划'],['release','对外交付']].map(([k,t])=>
    '<a href="'+path(k,p.id)+'"'+(active===k?' aria-current="page"':'')+'>'+t+'</a>').join('')+button('drawer-open','切换会话','quiet')+'</nav>';
}
function modelProvider(provider){return {openai:'OpenAI',deepseek:'DeepSeek',loopback:'本机兼容'}[provider??'loopback']??'未记录';}
function modelBox(binding,kind,node){
  const b=binding??{}, cfg='data-role="'+kind+'" data-node="'+esc(node??'')+'"';
  return '<div class="talk-local model-binding"><span>'+(b.model?
    ((b.provider??'loopback')==='loopback'?'本机模型：':modelProvider(b.provider)+'：')+esc(b.model)+' · 已受理 '+esc(b.used)+' / '+esc(b.request_limit)+' 次':
    '未配置模型，只做本机收件。')+'</span><div class="actions">'+
    button('role-model','设置角色模型','quiet',cfg)+(b.model&&(!b.provider||b.provider==='loopback')?
      (global.startup_health?.model_dispatch_paused?'<span>离线模式 · 不连接模型</span>':button('probe-local-role','检查模型清单','quiet',cfg)):'')+(b.model?button('disable-role','关闭模型','quiet',cfg):'')+'</div></div>';
}
function showModelCall(n,pid){
  const c=n.model_call;if(!c)return '';
  const r=c.result??{},u=r.usage??{};
  const status={queued:'等待派发',running:'本机模型处理中',cancelling:'正在确认本机进程退出',completed:'本机模型回复',incomplete:'回复不完整',
    failed:'调用失败（未自动重试）',unknown:'结果未知（未自动重试）',cancelled:'已停止本机接收',budget_blocked:'已达该角色调用上限',project_budget_blocked:'项目额度不足 · 未派发'};
  const issueLabels={group_target_changed:'交付项已换版，未发给模型。请核对新版后重新留言。',
    legacy_group_context:'旧版分组队列未派发，请核对后重新留言。',authentication_or_access:(c.provider??'loopback')==='loopback'?
      '本机服务拒绝认证或权限。若服务需要密钥，请在角色设置填正确端口的环境变量名。':'供应商拒绝认证或权限',missing_or_invalid_credential:'模型服务未发送：未找到有效密钥变量',restored_requires_fresh_request:'恢复副本未重发旧请求，需重新发出',
    admission_unreconciled:'请求已登记，但缺少运行记录，无法确认是否发出。',
    dispatch_uncertain:'启动过程异常，无法确认是否发出。',
    model_dispatch_interrupted:'工作台在启动任务时中断，未登记进程号。请先核对再决定是否重发。',
    worker_stopped_no_automatic_retry:r.local_deadline_exceeded?'本机等待超时，未收到完整回复。':'本机未收到完整回复，不自动重试。',
    dns_resolution_failed_not_sent:'无法解析模型服务地址，未发送请求。请检查所在环境的 DNS 和模型地址。',
    transport_outcome_unknown_no_auto_retry:'连接中断，请求结果未知，不自动重试',rate_limited:'供应商限流，不自动重试',
    provider_quota:'供应商余额或配额不足',external_disabled:'本次启动未开启外部模型，未发送'};
  const num=x=>Number.isSafeInteger(x)?x:'未上报';
  const phases={reserved:'项目额度已预留，尚未确认派发',in_flight:'项目额度已占用；调用进行中',
    observed:'已观测到响应 · 仍占用一个调用额度',unobserved:'未观测到响应 · 保留已占额度',
    released:'明确未派发 · 已归还项目额度',blocked:'项目额度不足 · 没有发出请求'};
  const budget=phases[c.project_budget_phase];
  const cancel=['queued','running'].includes(c.status)?button(c.role?.startsWith('supervisor:')?'interrupt-supervisor':'cancel-model',
    c.role?.startsWith('supervisor:')?'打断这一条':'停止这次调用','quiet',
    'data-note="'+esc(n.id)+'" data-project="'+esc(pid??'')+'"'):'';
  return '<aside class="talk-system model-call" data-status="'+esc(c.status)+'"><strong>'+esc((c.provider??'loopback')==='loopback'?(status[c.status]??c.status):modelProvider(c.provider)+' · '+(status[c.status]??c.status).replace('本机模型','模型'))+' · '+esc(c.model)+'</strong>'+
    (c.group_context?'<p><small>'+esc(c.group_context==='legacy'?'旧版分组记录 · 不带入新对话':n.target?'仅续接此交付项 V'+n.target_revision+' 的同设置对话':'仅续接本组未引用的同设置对话')+'</small></p>':'')+
    (r.text?'<p class="talk-note-body">'+esc(r.text)+'</p>':'')+
    (r.local_skills?.length?'<p>本次加载的本机技能：'+r.local_skills.map(x=>esc(x.name+' V'+x.version+' · '+x.sha256.slice(0,12))).join('、')+'</p>':'')+
    (r.issue&&r.issue!=='project_call_budget'?'<small>'+esc(issueLabels[r.issue]??r.issue)+'</small>':'')+(budget?'<p>'+esc(budget)+'</p>':'')+
    (r.usage_status&&r.usage_status!=='not_applicable'?'<p>输入 '+num(u.input_tokens)+' / 输出 '+num(u.output_tokens)+' token · 实际费用未核对</p>':'')+
    (r.local_stop==='confirmed'?'<small>本机进程已确认退出。</small>':r.local_stop==='not_started'?'<small>尚未派发。</small>':r.local_stop==='unconfirmed'?'<small>本机进程退出未核验。</small>':'')+
    (r.provider_stop==='unknown'?'<small>服务端是否停止：未知。</small>':'')+cancel+'</aside>';
}
function modelPlanCandidate(p,n){
  const c=p.plan_candidates?.[n.id];if(!c)return '';
  const text={invalid:'候选未通过验证：'+(c.error??'未知原因'),stale:'这份建议针对旧草案。请用现行计划重新请求。',
    accepted:'你已将这份建议采用为草案 V'+c.accepted_version+'。',ready:'候选计划基于草案 V'+c.base_version+'，尚未改动项目。'};
  return '<div class="talk-system plan-suggestion"><p>'+esc(text[c.status]??'')+'</p>'+
    (c.status==='ready'?button('review-plan-candidate','审阅计划建议','quiet','data-note="'+esc(n.id)+'"'):'')+'</div>';
}
function localSkills(p,node) {
  const data=p.local_skills;if(!data)return '';
  const role=node?'group:'+node.id:'supervisor:'+p.id;
  const valid=(s,x)=>x?.enabled&&x?.version===s.version&&x?.sha256===s.sha256&&x?.ready;
  const rows=data.catalog.map(s=>{
    const x=data.choices.find(x=>x.role===role&&x.name===s.name);
    const selected=x?.enabled&&x?.version===s.version;
    const ready=valid(s,x);
    const attrs='data-skill="'+esc(s.name)+'" data-version="'+esc(s.version)+'" data-node="'+esc(node?.id??'')+'"';
    const requirements=s.unmet.length?'缺少 '+s.unmet.map(d=>d.tool+' V'+d.version+'（当前 '+(d.available_version??'未安装')+'）').join('、'):
      s.requires.length?'依赖已核对：'+s.requires.map(d=>d.tool+' V'+d.version).join('、'):'无需工具依赖';
    return '<li><div><strong>'+esc(s.title)+'</strong> · V'+esc(s.version)+' · '+(s.source==='builtin'?'宿主内置':'本机文本')+' · '+
      (ready?'已启用':selected?'版本或依赖已变，未使用':'未启用')+'</div><p>'+esc(requirements)+' · SHA-256 <code>'+esc(s.sha256.slice(0,12))+'</code></p>'+
      '<div class="actions">'+button('inspect-skill','查看说明','quiet',attrs)+(selected?button('disable-skill','停用 '+s.title,'quiet',attrs):
        (!s.unmet.length?button('enable-skill',(x?.enabled?'切换至 '+s.version+' ':'启用 ')+s.title,'quiet',attrs):''))+'</div></li>';
  }).join('');
  return details('本机技能'+(node?' · '+node.title:' · 主管'),'<p>只作用于当前项目和此角色；说明不是工具授权。模型正文仅作为本机兼容模型资料。</p>'+
    '<ul class="statlist">'+rows+'</ul>'+(!node?button('import-skill','导入本机技能说明'):''));
}
function changeReceipts(p,id) {
  const items=(p.change_receipts??[]).filter(r=>r.change===id);
  if (!items.length) return '';
  const labels={pending:'待投递',inbox:'仅到组收件箱 · 尚无读取回执',dispatched:'正在派发 · 尚无读取回执',
    read:'本机核验器已读取改令 · 尚无产出',produced:'已产出对应版本 · 等待审核',approved:'对应版本已人工审核',
    paused:'只读副本 · 暂停',stale:'已换版 · 不再计入',interrupted:'执行已中断 · 无有效产出',unverified:'缺少对应回执 · 不能确认'};
  return '<section class="execution-receipts"><p>执行回执 · 收件不等于已读，产出不等于内容已按要求修改。</p><ul class="impact-receipts">'+
    items.map(r=>'<li data-receipt-state="'+esc(r.status)+'"><strong>'+esc(p.nodes.find(n=>n.id===r.group)?.title??'分组')+' / '+
      esc(p.slots.find(s=>s.id===r.slot)?.name??'交付项')+' V'+esc(r.revision)+'</strong> · '+esc(labels[r.status]??'待核对')+
      '<details><summary>核对记录</summary>改令指纹 <code>'+esc(r.requirement_sha256)+'</code>'+
      (r.run?'<br>运行 <code>'+esc(r.run)+'</code>':'')+(r.read_seq?'<br>读取回执 #'+esc(r.read_seq):'')+
      (r.produced_seq?'<br>产出回执 #'+esc(r.produced_seq)+' · <code>'+esc(r.output_sha256)+'</code>':'')+'</details></li>').join('')+
    '</ul></section>';
}

function renderConversation(p, node, drawer=false, coordinator=false) {
  const formID=drawer?'drawer-talk-form':'talk-form';
  const inputID=drawer?'drawer-message':'line-to-lead';
  const isGroup=!!node, who=coordinator?'搭档':node?.title??'主管';
  const preflight=p.status==='draft'&&!isGroup&&!coordinator;
  const supervisor=!coordinator&&!isGroup;
  const name=isGroup?node.title:p.name;
  const state=cache.get(p.id);
  const notes=coordinator?(state.coordinator_conversations??[]):(state.conversations??[]).filter(n=>(n.scope??null)===(node?.id??null));
  const possible=(coordinator?[]:workItems(p)).filter(w=>w.exact&&(!node||w.node===node.id));
  const activeTurn=supervisor?(notes.findLast(n=>n.model_call?.status==='running')??notes.findLast(n=>n.model_call?.status==='queued')):null;
  const pendingPlan=supervisor?notes.findLast(n=>n.model_call?.planning&&['queued','running'].includes(n.model_call?.status)):null;
  const interrupt=activeTurn?'<button class="button" name="interrupt_of" value="'+esc(activeTurn.id)+'" type="submit">发送并打断这一条</button>':'';
  const all=new Map(possible.map(w=>[w.id,w]));
  const draft=talkDrafts.get(scopeKey(p.id,coordinator?'coordinator':node?.id))??{};
  const intro=coordinator?'当前项目的总协调留言与主管及分组记录分开。':isGroup?'引用时模型仅续接本组同一交付项、同一版本的对话；不引用则单独聊。不会自动附上文件或执行改动。':preflight?'先在这里补充要求。到「项目计划」填写或修改目标、验收条件；你没确认前不会开工。':'集中对接项目目标、阶段和跨组影响；具体交付可以直接找对应分组。';
  const entries=notes.map(n=>{
    const item=n.target?all.get(n.target):null;
    const linked=n.change_id?(p.pending_changes??[]).find(c=>c.id===n.change_id):null;
    const target=n.target?'<a class="talk-chip" href="'+path('work',p.id,n.target)+'">'+esc(item?.title??'已引用交付项')+' · 引用时 V'+esc(n.target_revision)+'</a>':'';
    const flag=n.purpose==='revision'?'<span class="talk-chip">改令草稿</span>':'';
    const cmd=p.reallocation_commands?.find(x=>x.note===n.id);
    const phase={received:'改令已收到，尚未执行',awaiting_confirmation:'改令待确认',confirmed:'确认已收到，等待分配',
      sending_to_groups:'正在向相关组交付改令',succeeded:'相关组已收到重新分配',failed:'改令未执行'};
    const groups=cmd?.group_ids.map(id=>p.nodes.find(x=>x.id===id)?.title??id).join('、');
    const decision=cmd?'<aside class="talk-system" data-command-state="'+esc(cmd.state)+'"><strong>'+esc(phase[cmd.state])+'</strong>'+
      '<p>目标 V'+esc(cmd.target_version)+(groups?' · 受影响分组：'+esc(groups):'')+'</p>'+
      (cmd.error?'<p>'+esc(cmd.error)+'</p>':'')+
      changeReceipts(p,cmd.id)+'<details><summary>查看改令记录</summary><p>稳定命令编号 <code>'+esc(cmd.id)+'</code></p><ol>'+
      cmd.history.map(h=>'<li>步骤 '+esc(h.version)+'：'+esc(phase[h.state])+' · '+esc(new Date(h.at*1000).toLocaleTimeString('zh-CN'))+'</li>').join('')+
      '</ol></details></aside>':'';
    const ending=decision+(linked?changePreview(p,linked):
      n.change_confirmed&&!cmd?'<p class="talk-system">返工范围已确认。原消息和引用版本仍在。</p>':
      n.purpose==='revision'&&item?.status==='approved'&&item.version===n.target_revision&&!n.change_id&&!cmd?
        '<div class="actions">'+button(n.scope==null?'submit-reallocation':'proposal-note',n.scope==null?'建立正式改令':'预览返工影响','','data-note="'+esc(n.id)+'"')+'</div>':
      n.purpose==='revision'&&!n.change_id&&!cmd?'<p class="talk-system">此草稿暂不可预览：须选择当前已审核的成果版本。</p>':'');
    const delivery=n.delivery_status==='route_unavailable'?'<p class="talk-system">原本机模拟路线不可用，消息未发送。</p>'+
      button('redirect-legacy','改用本机收件','','data-note="'+esc(n.id)+'"'):
      n.delivery_status==='redirected_locally'?'<p class="talk-system">原消息已留档。经确认另发了一条本机收件。</p>':
      n.delivery_status==='received'?'<p class="talk-system">本机'+esc(who)+'接收器已收件；这不是模型回复。</p>':
      n.delivery_status==='interrupted'?'<p class="talk-system">本机接收中断；未自动重发。</p>':
      n.delivery_status?'<p class="talk-system">'+(p.status==='draft'&&n.delivery_phase!=='preflight'?'原话已入队，确认开工后本机收件。':'原话已入队，等待本机收件。')+'</p>':'';
    const reply=n.synthetic_reply?'<aside class="talk-system" aria-label="测试供应商·合成回复"><strong>测试供应商·合成回复</strong><p>'+
      esc(n.synthetic_reply.text.replace(/^合成测试·[^：]+：/,''))+'</p>'+(n.synthetic_reply.kind==='revision_suggestion'?
        '<p>这只是建议，没有生成或批准改令。</p>':'')+'</aside>':
      n.synthetic_requested&&n.delivery_status==='received'?'<p class="talk-system">合成回复未取得；没有执行改动。</p>':'';
    const feedback=p.requirement_feedback?.[n.id];
    const reviewed=(!coordinator&&n.delivery_status==='received'&&!n.synthetic_requested&&
      ((n.purpose==='note'&&!n.scope)||(n.purpose==='revision'&&n.change_confirmed)))?
      (feedback?(feedback.excluded?'<p class="talk-local">已撤下回顾来源。</p>':'<p class="talk-local">已标记：'+
        esc(feedback.label)+(feedback.transient?' · 仅本次':'')+'</p>'+button('clear-review-source','清除回顾来源','quiet',
        'data-source="'+esc(p.id)+'" data-note="'+esc(n.id)+'"')):button('mark-review-source','标记回顾来源','quiet','data-note="'+esc(n.id)+'"')):'';
    const date=new Date(n.at*1000).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});
    return '<article class="talk-note" data-memory-note="'+esc(n.id)+'" tabindex="-1"><div class="talk-note-meta"><strong>你</strong><span>'+esc(date)+'</span></div><p class="talk-note-body">'+esc(n.body)+'</p><div class="actions">' +target+flag+reviewed+'</div>'+(n.model_call&&!preflight?'':delivery)+reply +showModelCall(n,p.id)+modelPlanCandidate(p,n)+ending+'</article>';
  }).join('');
  const options=possible.map(w=>'<option data-version="'+esc(w.version)+'" value="'+esc(w.id)+'"'+(w.id===draft.target?' selected':'')+'>'+esc(w.title)+' · V'+esc(w.version)+'</option>').join('');
  const binding=coordinator?global.partner_model:isGroup?state.group_models?.[node.id]:state.supervisor_model;
  const changed=draft.body&&(draft.binding!==binding?.revision||draft.phase!==p.status||
    (draft.target&&draft.version!==all.get(draft.target)?.version));
  const composer='<form class="talk-composer" id="'+formID+'" data-project="'+esc(p.id)+'" data-binding="'+esc(binding?.revision??0)+'" data-phase="'+esc(p.status)+'" data-scope="'+esc(coordinator?'coordinator':node?.id??'')+'"><label for="'+inputID+'">'+(coordinator?'给搭档留言':isGroup?'在「'+esc(who)+'」留言':'给主管留言')+'</label>'+
    (changed?'<p class="talk-error" role="alert">接收设置、项目状态或引用版本有变化。草稿已保留，发送前需要重新核对。</p>':'')+
    (pendingPlan?'<p class="talk-local">主管正在准备候选分配；仍可继续留言。</p>':'')+
    '<textarea id="'+inputID+'" name="body" rows="3" maxlength="2000" placeholder="例如：第二节保留地图，删掉旁白。" required>'+esc(draft.body??'')+'</textarea>'+
    (coordinator?'<div class="talk-controls"><button class="button primary" type="submit">记录留言</button></div>':'<div class="talk-controls"><label class="talk-ref">引用交付项<select name="target"><option value="">不引用</option>'+options+'</select></label>'+
    (preflight?(p.supervisor_model?.model?'<label class="talk-check"><input type="checkbox" name="request_plan"'+(draft.request_plan?' checked':'')+'>请给候选计划</label>':''):'<label class="talk-check"><input type="checkbox" name="revision"'+(draft.revision?' checked':'')+' '+(!options?' disabled':'')+'>作为改令草稿</label>')+
    '<button class="button primary" type="submit">记录留言</button>'+interrupt+'</div>')+
    '<p class="talk-error" role="alert"'+(draft.error?'':' hidden')+'>'+esc(draft.error)+'</p></form>';
  const groups=isGroup?possible.map(w=>workRow(p,w)).join('')||emptyNote('这个小组还没有配置交付项。'):
    (p.status==='active'?p.nodes:[]).map(n=>'<a class="row" href="'+path('group',p.id,n.id)+'"><span class="item-icon">'+icon('folder')+'</span><span class="row-copy"><span class="row-title">' +esc(n.title)+'</span><span class="row-sub">'+esc(groupStatus(p,n))+'</span></span>'+arrow+'</a>').join('')||emptyNote('分组入口在确认项目计划后开放。');
  const aux='<aside class="talk-aside"><div class="section-top"><h2>'+ (isGroup?'本分组交付项':'项目分组') +'</h2></div>'+groups+'</aside>';
  const thread='<section class="talk-thread scope-thread" data-scope="'+esc(node?.id??'')+'" aria-label="'+esc(who)+'对话"><div class="talk-intro"><span class="token">'+(isGroup?'组':'主')+'</span><div><h2>'+esc(who)+'</h2><p>'+intro+'</p></div></div>'+
    (preflight?'<p class="talk-local">'+(binding?.model?'未开工 · 本机收件与模型建议分别记录。模型不能替你修改计划或确认开工。':'未开工 · 可本机收件。没有模型回复，计划由你填写和确认。')+'</p>':'')+
    modelBox(binding,coordinator?'partner':isGroup?'group':'supervisor',node?.id)+(coordinator?'':localSkills(p,node))+
    (entries?'<div class="talk-notes">'+entries+'</div>':emptyNote('还没有留言。你可以先写目标、具体修改，或引用一个交付项。'))+composer+'</section>';
  if(drawer)return thread;
  const conversation='<div class="talk-layout">'+thread+aux+'</div>';
  const preflightActions=p.supervisor_model?.model?button('request-plan-candidate','按当前目标请主管拟计划','primary')+
    '<a class="button" href="'+path('stages',p.id)+'">整理项目计划</a>':'<a class="button primary" href="'+path('stages',p.id)+'">整理项目计划</a>';
  setPage(heading(isGroup?'01 / 分组工作':'03 / 项目工作',name,isGroup?'项目：'+p.name:p.goal,
      isGroup?'<a class="button" href="'+path('links',p.id)+'">返回跨组衔接</a>':preflight?preflightActions:'<a class="button" href="'+path('release',p.id)+'">准备对外交付包</a>'+button('publish-summary','发布主管摘要','primary'))+projectNav(p,isGroup?'group':'project')+conversation,
    isGroup?node.title:p.name,
    isGroup?[['#home','项目运行'],[path('project',p.id),p.name],[path('ops',p.id),'组运行']]:[['#home','项目运行']]);
}
function draftContext(form) {
  const option=form.elements.target?.selectedOptions?.[0];
  return {binding:Number(form.dataset.binding),phase:form.dataset.phase,
    version:option?.value?Number(option.dataset.version):null};
}
function persistDraft(event) {
  const form=event.target.closest('.talk-composer');
  if(!form)return;
  const key=scopeKey(form.dataset.project,form.dataset.scope||null);
  const data=new FormData(form), target=data.get('target'), old=talkDrafts.get(key);
  const context=draftContext(form);
  $('.talk-error:last-child',form).hidden=true;
  // Polling or switching panes must not silently retarget a draft that was already being written.
  if(old?.body){
    context.binding=old.binding;context.phase=old.phase;
    if(target===old.target)context.version=old.version;
  }
  talkDrafts.set(key,{...context,body:data.get('body'),target,revision:data.has('revision'),request_plan:data.has('request_plan')});
}
const noAck='还没核实这条留言是否保存。没有自动重发，可保留原文再试。';
async function submitWithLookup(send,lookup){
  try{return await send();}
  catch(e){
    if(!(e instanceof TypeError||e instanceof SyntaxError||e.name==='TimeoutError'||e.name==='AbortError'))throw e;
    try{return await lookup();}catch{return null;}
  }
}
function confirmRepeat(prior,body,model,submit,destination=''){
  clearTimeout(flashTimer);$('#notice').hidden=true;
  const stamp=new Date(prior.at*1000).toLocaleString('zh-CN');
  confirmForm('已有相同留言，尚未重发',destination+stamp+' 已保存过这条原话。'+
    (model?'另发一条可能再次占用模型额度。':'另发一条会新增记录。'),
    '<p class="talk-note-body">'+esc(body)+'</p>','确认另发一条',submit);
  $('.actions [data-act="close-dialog"]',dialog).focus();
}
async function sendNote(form,submitter,planBody=null) {
  const pid=form.dataset.project, n=form.dataset.scope||null, data=new FormData(form), plan=planBody!==null;
  const buttons=plan?[submitter]:[...form.querySelectorAll('button[type="submit"]')],error=$('.talk-error:last-child',form);
  if(buttons.some(b=>b.disabled)||!form.isConnected||route().pid!==pid)return;
  const key=plan?'candidate:'+pid:scopeKey(pid,n),draft=talkDrafts.get(key),body=planBody??data.get('body');
  const context=draftContext(form), project=cache.get(pid);
  const coordinator=n==='coordinator';
  const binding=coordinator?global.partner_model:n?project.group_models?.[n]:project.supervisor_model;
  const who=coordinator?'搭档（总协调）':n?project.nodes.find(g=>g.id===n)?.title:'主管';
  const dest=project.name+' / '+who+' · '+(binding?.model??'仅本机收件')+'。';
  function clearSent(){
    if(plan||talkDrafts.get(key)!==draft)return;
    talkDrafts.delete(key);
    if(form.isConnected&&form.elements.body.value===body)form.elements.body.value='';
  }
  async function submit(repeat_of=null){
    const guard={binding_revision:context.binding,project_status:context.phase,repeat_of};
    const payload=coordinator?{body,...guard}:{body,target:plan?null:data.get('target')||null,purpose:!plan&&data.has('revision')?'revision':'note',
      request_plan:plan||data.has('request_plan'),observed_target_version:plan?null:context.version,
      interrupt_of:submitter?.name==='interrupt_of'?submitter.value:null,
      ...guard};
    const serial=JSON.stringify(payload),old=pendingNoteSends.get(key);
    const client=old?.serial===serial?old.client:crypto.randomUUID();
    pendingNoteSends.set(key,{serial,client});
    const send=name=>sendSupervisorTurn(name,pid,coordinator?null:n,{...payload,client_id:client});
    const ack=await submitWithLookup(
      ()=>send(coordinator?'send_coordinator_note':n?'submit_group_turn':'submit_supervisor_turn'),
      ()=>send(coordinator?'lookup_coordinator_note':'lookup_talk_turn'));
    if(ack?.state==='confirm_repeat'){
      if(form.isConnected&&talkDrafts.get(key)===draft)
        confirmRepeat(ack,body,binding?.model,()=>submit(ack.note_id),dest);
      return;
    }
    if(!ack?.accepted)throw Error(noAck);
    if(pendingNoteSends.get(key)?.client===client)pendingNoteSends.delete(key);
    const denied=ack.model_state==='project_budget_blocked'||ack.model_state==='budget_blocked';
    toast(ack.state==='found'?'已按编号核对：留言已保存，没有重发':
      plan?(denied?'已记录计划请求；项目额度不足，未派发':'已记录计划请求，仍可继续留言'):
      denied?who+'已收件；项目额度不足，本次模型回复未派发':
      ack.interruption_requested?'主管已收件；已登记打断前一条':ack.model_state==='not_configured'?'已记录本机；'+who+'未配置模型':who+'已收件');
    clearSent();void refresh(true);
  }
  error.hidden=true;buttons.forEach(b=>b.disabled=true);
  try{
    if(draft&&(draft.binding!==context.binding||draft.phase!==context.phase||draft.version!==context.version)){
      const ref=context.version?' 引用：'+form.elements.target.selectedOptions[0].textContent+'。':'';
      confirmForm('发送设置变了，草稿未发出',dest+ref+'核对后仍需手动发送。',
        '<p class="talk-note-body">'+esc(body)+'</p>','按当前设置保留草稿',()=>{
          talkDrafts.set(key,{...draft,...context});
        });
      $('.actions [data-act="close-dialog"]',dialog).focus();return;
    }
    await submit();
  }catch(e){
    if(e.message===noAck&&draft&&talkDrafts.get(key)===draft)draft.error=noAck;
    error.textContent=e.message;error.hidden=false;
    if(!form.isConnected||e.message!==noAck)toast(e.message);
    if(e.message!==noAck)void refresh(true);
  }finally{buttons.forEach(b=>b.disabled=false);}
}

const summaryLabels={progress:['进行中','live'],blocked:['阻断','alert'],completed:['业务已完成','good'],verification_completed:['核验已完成','good']};
function latestSummary(pid){return (cache.get(pid)?.board_proof?.level4_summaries??[]).at(-1);}
function renderPortfolio(name) {
  const visible=global.projects.map(p=>[p,latestSummary(p.id)]);
  const written=visible.filter(([,s])=>!!s).length;
  const rows=visible.map(([p,s])=>{
    const reversed=['completed','verification_completed'].includes(s?.kind)&&cache.get(p.id)?.completion_kind!==s.kind;
    const [status,tone]=reversed?['待重新验收','alert']:summaryLabels[s?.kind]??['未发布摘要',''];
    return '<tr><th scope="row"><a class="folio-link" href="'+path('project',p.id)+'">'+esc(name(p))+' <span aria-hidden="true">↗</span></a></th>'+
      '<td><span class="tag '+tone+'">'+status+'</span></td><td>'+
      (reversed?'<p class="folio-note" role="status"><strong>项目进度已回退，原完成结论已失效。</strong> 以下为主管上次发布的摘要：</p>':'')+
      (s?'<p class="folio-note">'+esc(s.body.message)+'</p>':
      '<p class="folio-note dim">主管尚未发布摘要。</p>')+'</td></tr>';
  }).join('');
  const overview=rows?'<div class="folio-heading"><h2>项目清单</h2><p>'+written+' / '+visible.length+' 个项目已发布主管摘要</p></div>'+
    '<table id="portfolio-summary" class="folio-table"><thead><tr><th scope="col">项目</th><th scope="col">整体状态</th><th scope="col">主管最近发布</th></tr></thead><tbody>'+rows+'</tbody></table>':
    emptyNote('还没有项目。先新建，然后在该项目中发布主管摘要。');
  setPage(heading('04 / 主管摘要','项目总览','主管发布整体进度。必交项退回时单独提示，保留原摘要。',
    button('new','新建项目','primary'))+overview+'<p class="demo-note">本机工作区 · 外部模型按角色显式配置</p>','项目总览');
}
function groupStatus(p,n) {
  const list=(p.slots??[]).filter(w=>w.node===n.id);
  if(!list.length)return '未规划交付项';
  const accepted=list.filter(w=>w.status==='approved').length;
  const blocked=list.filter(w=>['evidence_pending','stopped','diagnosed','waiting','invalid_receipt'].includes(w.status)).length;
  return accepted+' / '+list.length+' 项通过'+(blocked?' · '+blocked+' 项暂待推进':'');
}
function workLink(p,slot) {
  return '<a class="version-link" href="'+path('work',p.id,slot.id)+'">'+esc(slot.name)+' <span>V'+esc(slot.version)+'</span></a>';
}
function groupLink(p,id,names,what) {
  const n=names.get(id);
  return n&&p.status==='active'?'<a class="line-group" aria-label="'+esc(what?'进入'+n+'分组对话':n)+'" href="'+path('group',p.id,id)+'">'+esc(n)+'</a>':esc(n??'未找到分组');
}
function renderLinks(p) {
  const prior=$('.impact-receipts [aria-current="location"]',main)?.dataset.target;
  const slots=new Map((p.slots??[]).map(s=>[s.id,s])), names=new Map(p.nodes.map(n=>[n.id,n.title]));
  const statusName=(s)=>labels[s.status]?.[0]??'状态未记录';
  const rows=[];
  for(const consumer of slots.values()){
    for(const id of consumer.inputs){
      const supplier=slots.get(id);
      if(!supplier||supplier.node===consumer.node)continue;
      const bound=consumer.bound_inputs[id],read=(consumer.run?.inputs_read??{})[id];
      const match=!!read&&!!bound&&read.version===bound.version&&read.sha256===bound.sha256;
      const receipt=bound?(match?'已核对实际读取':'已锁定 · 等实际读取'):'尚未锁定输入';
      const digest=bound?.sha256?'<code>'+esc(bound.sha256.slice(0,12))+'</code>':'';
      rows.push('<tr><td>'+workLink(p,supplier)+'<small>'+groupLink(p,supplier.node,names,true)+' · '+esc(statusName(supplier))+'</small></td>'+
        '<td>'+workLink(p,consumer)+'<small>'+groupLink(p,consumer.node,names,true)+' · '+esc(statusName(consumer))+'</small></td>'+
        '<td><span class="tag '+(match?'good':'')+'">'+receipt+'</span>'+(bound?'<small>所用输入 V'+esc(bound.version)+' · '+digest+'</small>':'')+'</td></tr>');
    }
  }
  const table=rows.length?'<table class="folio-table link-table"><thead><tr><th scope="col">交付来源</th><th scope="col">下游接收</th><th scope="col">本轮绑定证据</th></tr></thead><tbody>'+rows.join('')+'</tbody></table>':emptyNote('目前没有跨组输入。组内交付仍在各分组中查看。');
  const pending=(p.pending_changes??[]).map(c=>changePreview(p,c)).join('');
  const historical=(p.board_proof?.level3_changes??[]).slice().reverse().map(c=>{
    const hits=(p.board_proof?.inbox??[]).filter(row=>row.tier===2&&row.change_id===c.id);
    const affected=Object.keys(c.rework).map(id=>slots.get(id)).filter(Boolean);
    const receipt=hits.flatMap(h=>h.body.impact.flatMap(i=>i.path)).map(x=>'<li>'+
      esc(slots.get(x.producer_slot)?.name??'原交付')+' V'+esc(x.binding.version)+' → '+esc(slots.get(x.consumer_slot)?.name??'下游交付')+
      ' · '+(x.input_consumption==='verified_read'?'原运行实际读取已核对':'原运行已锁定，未证实实际读取')+' · <code>'+esc(x.binding.sha256.slice(0,12))+'</code></li>').join('');
    const automation=(p.board_proof?.automation_jobs??[]).filter(j=>j.change_id===c.id);
    const records=automation.map(j=>{
      if(j.kind==='creative_judgment'){
        const target=path('links',p.id,j.change_id,j.group_id);
        const mark=target===location.hash?' aria-current="location" tabindex="-1" data-target="'+esc(target)+'"':'';
        const resolved=j.result?.status==='resolved_by_human';
        return '<li'+mark+'><strong>'+esc(names.get(j.group_id)??'接收组')+' · '+
          (resolved?'已登记人工判断':j.request.required===false?'选做判断':'必需判断')+'</strong> · '+esc(j.request.decision)+
          (resolved?' · '+esc(j.result.rationale):' '+button('resolve-creative','登记人工判断','quiet',
            'data-change="'+esc(j.change_id)+'" data-group="'+esc(j.group_id)+'"'))+'</li>';
      }
      if(!j.result)return '<li>等待本机脚本核对。</li>';
      const verified=j.result.status==='verified';
      return '<li><strong>'+ (verified?'本机脚本核验通过':'本机脚本发现缺少依据') +'</strong> · '+
        esc(Number(j.result.elapsed_ms).toFixed(2))+' ms · 仅核验已审核旧输入及读取回执；未调用外部模型。</li>';
    }).join('');
    const waiting=(p.board_proof?.outbox??[]).filter(r=>r.tier===2&&r.change_id===c.id&&
      !automation.some(a=>a.kind==='creative_judgment'&&a.group_id===r.group_id)).map(r=>
        button('add-creative','登记判断 · '+(names.get(r.group_id)??'接收组'),'quiet',
          'data-change="'+esc(c.id)+'" data-group="'+esc(r.group_id)+'"')).join('');
    return '<article class="impact-line"><h3>'+esc(c.reason)+'</h3><p><strong>已批准范围</strong> '+affected.map(x=>esc(x.name)+' V'+esc(c.rework[x.id].from)+' → V'+esc(c.rework[x.id].from+1)).join('、')+
      '</p>'+changeReceipts(p,c.id)+(receipt?'<ul class="impact-receipts">'+receipt+'</ul>':'<p>没有可显示的跨组旧输入回执。此改动不会自动更新主管摘要。</p>')+
      (records?'<ul class="impact-receipts" aria-label="实际处理类型">'+records+'</ul>':'')+(waiting?'<div class="actions">'+waiting+'</div>':'')+'</article>';
  }).join('');
  const nav=(p.status==='active'&&p.nodes.length)?'<nav class="link-scope-nav" aria-label="进入项目分组"><span>进入分组</span>'+
    p.nodes.map(n=>groupLink(p,n.id,names,true)).join('')+'</nav>':'';
  setPage(heading('02 / 跨组衔接','输入、交付与变更',p.name+' · 这里只看依赖证据和改动影响，不是群聊。')+projectNav(p,'links')+
    '<section class="link-pane"><div class="folio-heading"><h2>跨组输入</h2><p>显示真实绑定及读取回执</p></div>'+table+nav+'</section>'+
    '<section class="link-pane"><div class="folio-heading"><h2>改动影响</h2><p>批准前只是预览，历史回执独立保留</p></div>'+
    (pending||historical?pending+historical:emptyNote('没有待确认或已批准的跨组影响。'))+'</section>','跨组衔接',
    [['#home','项目运行'],[path('project',p.id),p.name]]);
  const target=$('.impact-receipts [aria-current="location"]',main);
  if(target&&prior!==target.dataset.target)requestAnimationFrame(()=>{
    if(target.isConnected){target.scrollIntoView({block:'center'});target.focus({preventScroll:true});}
  });
}

const fmtCount=new Intl.NumberFormat('zh-CN',{maximumFractionDigits:0});
const runType = {fixed_local:'本机核验工具',local_test_worker:'本机测试执行器',legacy_not_recorded:'运行来源未记录'};
const scopeFor = (p,node) => new Set([node.id,...(p.slots??[]).filter(x=>x.node===node.id).map(x=>x.id)]);
const lastOf=(list)=>list.at(-1);
function tokenCell(rows,key) {
  const calls=rows.flatMap(row=>row.calls??(row.receipt?[row]:[]));
  const numeric=calls.filter(call=>Number.isSafeInteger(call.receipt?.usage?.[key])&&call.receipt.usage[key]>=0);
  if(!numeric.length) {
    const notApplicable=rows.length>0&&rows.every(x=>x.usage_status==='not_applicable');
    return '<span class="ops-muted">'+(notApplicable?'不适用':'未上报')+'</span>';
  }
  const reportedSources=new Set(numeric.map(x=>x.receipt.source));
  const known=[...reportedSources].map(x=>x==='loopback_text_model'?'本机模型上报':['openai','deepseek'].includes(x)?modelProvider(x)+' 上报':'测试回执');
  const total=numeric.reduce((sum,x)=>sum+BigInt(x.receipt.usage[key]),0n);
  const possible=calls.length;
  return '<strong class="ops-number">'+fmtCount.format(total)+'</strong><small>'+esc(known.join(' + '))+
    (numeric.length<possible?' · '+numeric.length+'/'+possible+' 次':'')+'</small>';
}
function opProgress(p,slots) {
  const accepted=slots.filter(s=>s.status==='approved'&&s.board_evidence).length;
  const affected=[
    ...['model_failed','budget_blocked','verify_unconfirmed','model_paused','model_cancelled','model_pending'].map(k=>[[k],labels[k][0]]),
    [['evidence_pending'],'缺少交付证据'],[['legacy_review'],'旧审批待复核'],
    [['invalid_receipt'],'输入回执不一致'],
    [['stopped','diagnosed','stopping'],'待诊断或接手'],
    [['review'],'待审核'],
    [['waiting'],'等上游通过'],
    [['running','starting'],'执行中'],
    [['ready'],'可以开始']
  ];
  let msg=p.status==='draft'?'计划未确认':!slots.length?'未登记交付项':accepted===slots.length?'本组交付已通过':'尚待推进';
  let tone=p.status==='draft'?'':accepted&&accepted===slots.length?'good':'';
  if(p.status==='active') for(const [statuses,name] of affected){
    const first=slots.find(s=>statuses.includes(deliveryPhase(p,s)));
    if(first){msg=name+' · '+first.name;tone=labels[deliveryPhase(p,first)]?.[1]||'warn';break;}
  }
  return '<strong class="ops-number" aria-label="'+accepted+' 个已验收，共 '+slots.length+' 项">'+accepted+' / '+slots.length+'</strong>'+
    '<small class="ops-progress '+tone+'">'+esc(msg)+'</small>';
}
function opModel(p,n,rows) {
  const configured=p.group_models?.[n.id], currentModel=configured?.model;
  if(currentModel)return '<span class="ops-engine">'+esc(currentModel)+'</span><small>'+esc(configured.provider==='openai'||configured.provider==='deepseek'?modelProvider(configured.provider):'本机文本模型')+' · '+esc(configured.used)+' / '+esc(configured.request_limit)+' 次</small>';
  const runtime=global.monitor_runtime?.executor_kind,last=lastOf(rows);
  const replied=(p.conversations??[]).some(x=>x.scope===n.id&&x.synthetic_reply?.synthetic===true);
  let body=last?runType[last.executor_kind]??'运行来源未记录':'还没有运行';
  const active=rows.findLast(x=>['starting','running','stopping'].includes(x.state));
  if(active){body=runType[active.executor_kind]??'运行来源未记录';}
  const tip='当前默认：'+(runType[runtime]??'未配置执行器');
  return '<span class="ops-engine" title="'+esc(tip)+'">'+esc(body)+'</span><small>未配置外部模型'+
    (replied?' · 有合成回复':'')+'</small>';
}
function opContext(rows) {
  // No provider has supplied scoped context occupancy and its matching limit.
  // Token usage, transcript count and proc memory are deliberately not substitutes.
  const now=rows.findLast(x=>['starting','running','stopping'].includes(x.state))??lastOf(rows);
  const native=(now?.executor_kind??global.monitor_runtime?.executor_kind)==='fixed_local';
  return '<span class="ops-muted">'+(native?'不适用':'未上报')+'</span>';
}
function budgetPanel(quota) {
  if(!quota)return '';
  const labels=[['reserved','已预留'],['in_flight','进行中'],['observed','已观测'],['unobserved','未观测'],['released','明确未发已归还'],['blocked','额度不足未派发']];
  const remaining=quota.limit===null?'未设项目上限 · 已占用 '+quota.occupied+' 次':
    '已占用 '+quota.occupied+' / '+quota.limit+' 次 · 剩余 '+quota.remaining+' 次';
  return '<section class="callout project-budget" aria-label="项目模型调用额度"><div class="actions"><h2>项目模型调用额度</h2>'+
    button('project-call-budget','设置项目额度','quiet')+'</div><p>'+esc(remaining)+'</p>'+
    '<ul class="statlist">'+labels.map(([k,t])=>'<li><strong>'+t+'</strong> <span>'+esc(quota[k])+' 次</span></li>').join('')+'</ul>'+
    '<p>该项目各角色共享。不算本机核验；已发但未确认响应不归还。实际费用未知。</p></section>';
}
function renderOps(selected) {
  let count=0;
  const body=[selected].map(p=>{
    const data=cache.get(p.id);
    if(!data)return '';
    const active=p.status==='active', project='<a class="ops-project" href="'+path('project',p.id)+'">'+esc(p.name)+'</a>';
    if(!data.nodes.length)return '<tr class="ops-first"><th scope="row">'+project+'</th><td colspan="6" class="ops-muted">还没有项目分组；进入项目设置计划。</td></tr>';
    return data.nodes.map((n,i)=>{
      count++;
      const ids=scopeFor(data,n);
      const modelCalls=[...(data.conversations??[]).filter(note=>note.scope===n.id).map(note=>note.model_call),
        ...(data.model_delivery_calls?.[n.id]??[])].filter(call=>call?.admitted).map(call=>({
          usage_status:call.result?.usage_status,receipt:{source:(call.provider??'loopback')==='loopback'?'loopback_text_model':call.provider,usage:call.result?.usage}
      }));
      const baseRows=(data.usage_ledger?.rows??[]).filter(r=>ids.has(r.node_id));
      const rows=modelCalls.length?[...baseRows,{calls:modelCalls}]:baseRows;
      const slots=(data.slots??[]).filter(x=>x.node===n.id);
      const name=active?'<a class="ops-group" href="'+path('group',p.id,n.id)+'">'+esc(n.title)+'</a>':
        '<span class="ops-muted">'+esc(n.title)+'</span><small>未开放对话</small>';
      return '<tr class="'+(i===0?'ops-first':'')+'"><th scope="row">'+project+'</th><td>'+name+'</td><td>'+opModel(data,n,rows)+'</td>'+
        '<td>'+((data.group_models?.[n.id]?.model||modelCalls.length)?'<span class="ops-muted">未上报</span>':opContext(rows))+'</td><td>'+opProgress(p,slots)+'</td><td class="ops-token">'+tokenCell(rows,'input_tokens')+'</td>'+
        '<td class="ops-token">'+tokenCell(rows,'output_tokens')+'</td></tr>';
    }).join('');
  }).join('');
  const table=body?'<div class="ops-scroll"><table id="group-operations" class="ops-table"><colgroup><col class="ops-project-col"><col class="ops-group-col"><col class="ops-model-col"><col class="ops-context-col"><col class="ops-progress-col"><col class="ops-token-col"><col class="ops-token-col"></colgroup>'+
    '<thead><tr><th scope="col">项目</th><th scope="col">分组</th><th scope="col">模型 / 执行器</th><th scope="col">上下文占用</th><th scope="col">交付进度</th><th scope="col">输入 token</th><th scope="col">输出 token</th></tr></thead>'+
    '<tbody>'+body+'</tbody></table></div>':emptyNote('还没有项目。新建项目、确认分组后可跟踪运行。');
  setPage('<header class="ops-head"><div><h1>组运行</h1><p>'+esc(selected.name)+' · '+count+' 个分组</p></div></header>'+
    projectNav(selected,'ops')+budgetPanel(selected.project_call_budget)+table+
    '<p class="ops-caption">Token 按组累计已上报的调用；同一调用只记一次，未上报不补成 0。模型用量和测试回执注明来源；上下文占用与实际费用未核对。</p>',
    '组运行',[['#home','项目运行'],[path('project',selected.id),selected.name]]);
}

let drawerState=null;
function drawDrawer(){
  const box=$('#scope-drawer'), p=cache.get(drawerState?.pid);
  box.hidden=!drawerState||!p;
  if(box.hidden){box.innerHTML='';return;}
  const s=drawerState.scope;
  const group=s==='supervisor'||s==='coordinator'?null:p.nodes.find(x=>x.id===s);
  const choices=[['coordinator','搭档（总协调）'],['supervisor','主管'],...(p.status==='active'?p.nodes.map(n=>[n.id,n.title]):[])];
  const options=choices.map(([id,n])=>'<option value="'+esc(id)+'"'+(s===id?' selected':'')+'>'+esc(n)+'</option>').join('');
  const content=renderConversation(p,group,true,s==='coordinator');
  paintPanel(box,'<header><div><h2>会话</h2><p>切换不影响当前看板</p></div><button type="button" class="icon-button" data-act="drawer-close" aria-label="关闭会话">×</button></header>'+
    '<label for="conversation-scope">对话对象</label><select id="conversation-scope">'+options+'</select>'+content);
  inspectionControls(box);
}
function projectWork(p) {
  const slots=p.slots??[];
  const verified=slots.filter(s=>s.status==='approved'&&s.board_evidence).length;
  const blocking=slots.filter(s=>['model_failed','model_paused','budget_blocked','verify_unconfirmed','legacy_review','evidence_pending','invalid_receipt','stopped','diagnosed','stopping'].includes(deliveryPhase(p,s)));
  const first=blocking[0];
  const doing=slots.filter(s=>['running','starting','model_pending'].includes(deliveryPhase(p,s)));
  const ready=slots.find(s=>['ready','model_cancelled'].includes(deliveryPhase(p,s)));
  const inReview=slots.find(s=>s.status==='review');
  const old=latestSummary(p.id);
  let activity=p.status==='draft'?'正在拟定项目计划':doing.length?doing.map(x=>x.name).join('、')+'执行中':
    inReview?inReview.name+'等待审核':ready?'接下来：'+ready.name:
    verified&&verified===slots.length?'当前交付已全部验收':first?'等待处理受阻交付':slots.length?'等待上游输入':'尚未登记交付项';
  if(p.delivery_status?.decisions&&verified===slots.length)activity='交付项已审，待结项';
  if(['failed','blocked','verification_only','inspection_only'].includes(p.delivery_status?.state))activity=labels[p.delivery_status.state][0];
  const hold=p.status==='draft'?'未确认开工':first?(labels[shownState(first,deliveryPhase(p,first))]?.[0]??'待处理')+' · '+first.name:
    old?.kind==='blocked'?'主管已发布阻断':'未记录';
  return {verified,total:slots.length,activity,hold,flag:!!first||old?.kind==='blocked'};
}
function renderSetup(settings=false){
  const h=global.startup_health;
  const t=global.workspace_tool_consent, archive=global.workspace_text_consent;
  if(!h||!t){
    setPage(heading('本机工作区','本机设置','当前数据未就绪，请刷新。',button('refresh','重新加载','primary')),'本机设置');
    return;
  }
  const configuration='<section class="setup-sheet" aria-label="工作区配置">'+
    '<div class="setup-row"><div><h2>本机称呼</h2><p>'+esc(global.profile?.owner_name?'你：'+global.profile.owner_name:'你的称呼可以留空。')+'</p><p>搭档：'+esc(global.profile?.display_name??'未设置。创建项目前需要名称。')+'</p></div>'+button('profile','设置搭档名称',global.profile?'':'primary')+'</div>'+
    '<div class="setup-row"><div><h2>搭档模型 <small>可选</small></h2><p>保存不发测试请求。未设置时仍可记录原话和人工建草案；不会假装有模型回复。</p>'+modelBox(global.partner_model,'partner')+'</div></div>'+
    '<div class="setup-row"><div><h2>本机附件工具 <small>可选</small></h2><p>'+(t.enabled?'已启用':'未启用')+'。只能复制指定的已审附件，每次单独授权。</p></div>'+
    button('workspace-tool-consent',t.enabled?'关闭附件工具':'启用附件工具')+'</div>'+
    (archive?'<div class="setup-row"><div><h2>本机正文归档 <small>可选</small></h2><p>'+(archive.enabled?'已启用':'未启用')+'。仅将已审业务原文保存为 .txt，生成后另行复核。</p></div>'+
    button('workspace-text-consent',archive.enabled?'关闭正文归档':'启用正文归档')+'</div>':'')+
    '<div class="setup-row"><div><h2>工作区健康</h2><p>本机服务可达，SQLite 已读。'+(h.executor==='test_worker'?'当前使用测试执行器，不适合实际项目。':'固定核验执行器已选择，尚无试运行结果。')+'</p>'+
    '<p>'+(h.model_dispatch_paused?'离线模式没有连接模型。本机审批、下载和定时检查不受影响。':h.external_enabled?'宿主允许配置具名外部路线；仍须对每个角色授权。':'默认不连外部模型，只允许本机回环。')+'</p></div></div>'+
    '</section>';
  if(settings){
    setPage(heading('本机工作区','本机设置','主管和各组的模型在项目内单独设置。工作台不收 API 密钥。')+configuration,'本机设置');
    return;
  }
  return '<section class="first-run" aria-labelledby="first-run-title"><h2 id="first-run-title">欢迎使用项目工作室</h2>'+
    '<p>先设置你和搭档的称呼。准备好后说一句需求，草案由你审，确认后才开工。</p>'+configuration+
    '<div class="actions"><a href="#intake" class="button '+(global.profile?'primary':'')+'">给搭档留言</a>'+button('new','新建项目')+'</div></section>';
}

function zoneOffset(n,prefix=true){
  const pad=x=>String(x).padStart(2,'0');
  return (prefix?'UTC':'')+(n<0?'-':'+')+pad(Math.floor(Math.abs(n)/60))+':'+pad(Math.abs(n)%60);
}
function renderDigest(r,time){
  const displayStatus=s=>({draft_returned:'退回改修',failed:'执行失败',timed_out:'超时'}[s]??labels[s]?.[0]??s);
  const items=(p,items)=>items.length?'<ul>'+items.map(x=>'<li>'+
    workLink(p,{id:x.id,name:x.title,version:x.version})+' · '+esc(displayStatus(x.status))+
    (x.task_id?' · 汇总时第 '+esc(x.attempt)+' 次尝试 <code>'+esc(x.run_id.slice(0,12))+'</code>':'')+
    (x.dependencies.length?' · 等 '+esc(x.dependencies.join('、')):'')+'</li>').join('')+'</ul>':'<p>无</p>';
  const projects=r.projects.map(p=>{
    const state={first:'首次汇总',changed:'有变化',unchanged:'无变化'}[p.change_state];
    const decisions=p.decisions.map(x=>'<li><a href="'+path(x.source==='project'?'stages':'links',p.id)+'">'+esc(x.kind)+'</a> · '+esc(x.id.slice(0,12))+'</li>').join('');
    const events=p.events.map(e=>'<li>'+esc(e.label)+' · '+esc(time(e.at))+' <small>'+esc((e.source==='project'?'项目事件':'交付事件')+' #'+e.seq)+'</small></li>').join('');
    return '<section class="plan-preview digest-project"><h3><a href="'+path('project',p.id)+'">'+esc(p.name)+'</a></h3><p><strong>'+esc(state)+
      '</strong> · 已通过 '+p.approved+' / '+p.total+' 项'+(p.status==='draft'?' · 未开工':'')+'</p>'+
      (p.published?'<p>主管已发布（'+esc(summaryLabels[p.published.kind]?.[0]??p.published.kind)+'）：'+esc(p.published.message)+
        ' <small>'+esc(p.published.request_id)+'</small></p>':'')+
      '<p><strong>变化</strong> · 时间窗内 '+p.event_count+' 条新事件'+(p.events.length<p.event_count?'（仅列最近 '+p.events.length+' 条）':'')+'</p>'+
      (events?'<ul>'+events+'</ul>':'')+(p.changes_outside_window?'<p>另有早于所选时间窗的变化，详情未纳入。可打开项目事件查阅。</p>':'')+
      '<p><strong>交付阻断</strong></p>'+items(p,p.blocked)+
      '<p><strong>待决定</strong></p>'+(decisions?'<ul>'+decisions+'</ul>':'<p>无</p>')+
      '<p><strong>当前待验</strong></p>'+items(p,p.review)+'</section>';
  }).join('');
  return '<p>回看 '+esc(time(r.window_start))+' 至 '+esc(time(r.captured_at))+' · 本机记录，未调用模型</p>'+projects;
}
function renderBackgroundJobs(){
  const entries=global.background_jobs??[];
  const names={active:'已启用',paused:'已暂停',cancelled:'已取消',finished:'已结束'};
  const jobs={copy_approved_file:'本机复制已审附件',project_progress:'检查项目交付进度',approval_backlog:'检查待审与阻断',project_digest:'项目汇总',requirement_review:'需求回顾'};
  const runState={dispatched:'已派发到交付项',blocked:'已拦截，未派发',queued:'等待运行',running:'已认领，核对中',completed:'已完成',failed:'检查失败',cancelled:'已取消',interrupted:'执行中断，未自动重投'};
  const sections=entries.map(j=>{
    const attr='data-job="'+esc(j.id)+'"';
    const offset=j.digest?.offset_minutes;
    const time=v=>v==null?'—':(offset==null?new Date(v*1000).toLocaleString('zh-CN',{hour12:false}):
      new Date((v+offset*60)*1000).toISOString().slice(0,19).replace('T',' ')+' '+zoneOffset(offset));
    const copy=j.copy,slot=copy?cache.get(j.project)?.slots.find(s=>s.id===copy.slot):null;
    const controls=copy&&j.status==='active'&&j.due===null?'':(j.status==='active'?button('background-pause','暂停','quiet',attr):j.status==='paused'?button('background-resume','恢复','quiet',attr):'')+
      (['active','paused'].includes(j.status)?button('background-cancel','取消计划','quiet',attr):'')+
      (j.digest&&j.status!=='cancelled'&&!(j.history??[]).some(h=>h.trigger_kind==='manual'&&['queued','running'].includes(h.status))?
        button('digest-run','立即运行','quiet',attr):'');
    const runs=(j.history??[]).map((v,i)=>{
      const r=v.report;
      const counts=r&&!j.digest&&!copy?'已通过 '+r.approved+' / '+r.total+' 项；待审 '+(r.states.review??0)+'；被阻断 '+(r.states.waiting??0)+' · 模型调用 0':
        v.status==='interrupted'?'没有可核验结果；已认领的检查不会在重启时重复派发。':'—';
      const content=copy?'<p>'+esc(r?.run?'本轮运行 '+r.run.slice(0,12)+' · 不会自动重投':
        r?.reason?r.reason+'。未自动重试。':v.status==='interrupted'?'未确认派发结果，请打开交付项核对。未自动重试。':'正在核对当前授权。')+'</p>':
        r?.kind==='requirement_review'?'<p>有效范围 '+r.project_count+' 个项目 · 发现 '+r.matching_rules+
        ' 项重复或冲突 · 排除 '+r.one_off_excluded+' 个临时例外 · <a href="#memory">去记忆中心审核</a></p>':
        r&&j.digest?'<details data-digest="'+esc(v.occurrence)+'"'+(i===0?' open':'')+'><summary>查看本次汇总</summary>'+renderDigest(r,time)+'</details>':'<p>'+esc(counts)+'</p>';
      return '<li><strong>'+esc(time(v.planned))+' · '+esc(runState[v.status]??v.status)+(j.digest?' · '+(v.trigger_kind==='manual'?'立即运行':'定时'):'')+'</strong>'+
        (v.skipped?'<p>合并跳过 '+esc(v.skipped)+' 次更早到期</p>':'')+'<p><small>认领 '+esc(time(v.started))+' · 结束 '+esc(time(v.finished))+' · '+esc(v.occurrence.slice(0,12))+'</small></p>'+content+'</li>';
    }).join('');
    const scope=j.digest?j.digest.scope.map(p=>'<a class="ops-group" href="'+path('project',p.id)+'">'+esc(p.name)+'</a>').join('、'):
      '<a class="ops-group" href="'+path('project',j.project)+'">'+esc(j.project_name)+'</a>';
    const caption=copy&&j.status==='finished'?(runState[j.history?.[0]?.status]??'预约结束'):names[j.status];
    const repeat={86400:'每天',604800:'每周'}[j.interval_s]??(j.interval_s?'每 '+esc(j.interval_s/60)+' 分钟':'一次');
    return '<section class="result schedule-card" data-job="'+esc(j.id)+'"><div class="overline">'+esc(caption??j.status)+'</div><h2>'+esc(j.title)+'</h2>'+
      '<p>'+scope+(copy?'（'+esc(j.project.slice(0,8))+'）':'')+' · '+esc(jobs[j.action])+' · '+repeat+(j.digest?' · 回看 '+esc(j.digest.lookback_minutes/60)+' 小时':'')+'</p>'+
      (copy?'<p>'+esc(copy.source_path)+' V'+esc(copy.source_version)+' → '+esc(copy.output_name)+'</p><p><a class="version-link" href="'+path('work',j.project,copy.slot)+'">'+
        esc(copy.name)+' · 预约时 V'+esc(copy.revision)+' ↗</a> '+(slot&&slot.version===copy.revision?
        (slot.run&&j.history?.[0]?.report?.run===slot.run.id?tag(slot.status):''):'<small>请核对当前版本</small>')+'</p>':'')+
      (copy&&j.due===null&&j.status!=='active'?'<p>原定 '+esc(time(j.anchor))+'</p>':'<p><strong>下一次</strong> '+esc(j.due===null&&j.status==='paused'?'暂停中':time(j.due))+(j.due===null&&j.status==='active'?'（正在处理一次性任务）':'')+'</p>')+
      '<div class="actions">'+controls+'</div>'+(runs?'<details data-schedule="'+esc(j.id)+'" open><summary>执行历史（最近 20 次）</summary><ul class="statlist">'+
      runs+'</ul></details>':'<p>还没有执行记录。</p>')+'</section>';
  }).join('');
  const controls=global.projects.length?button('digest-create','新建项目汇总','primary')+button('background-create','新建后台任务','quiet')+button('requirement-create','启用需求回顾','quiet'):'';
  setPage(heading('工作室','后台任务','关掉浏览器不影响已启动的本机服务。电脑关机、休眠或服务退出时不运行。',controls)+
    '<div class="plan-preview"><p>要定时复制文件，请从交付项点「预约一次处理」。结果留在本机，仍须人工审核。不调用模型或外发。</p>'+
    '<p>循环检查停机后只补最近一轮，暂停期间不补。</p></div>'+
    (sections?'<div class="project-list">'+sections+'</div>':emptyNote(global.projects.length?'还没有计划。':'请先建一个项目，再添加只读检查。')),
    '后台任务',[['#home','项目运行']]);
}
function renderProjectOps(inbox,name){
  if(!global.projects.length&&global.startup_health&&global.workspace_tool_consent){
    setPage('<header class="ops-head"><div><h1>项目运行</h1></div></header>'+renderSetup(),'项目运行');
    return;
  }
  const rows=global.projects.map(pr=>{
    const p=cache.get(pr.id);
    if(!p)return '';
    const w=projectWork(p),items=inbox.get(p.id);
    const hold=items.length?decisionLink(p,items)+(w.flag?'<small>'+esc(w.hold)+'</small>':''):esc(w.hold);
    return '<tr><th scope="row"><a class="ops-project" href="'+path('project',p.id)+'">'+esc(name(p))+'</a></th>'+
      '<td>'+esc(w.activity)+'</td><td><strong class="ops-number">'+w.verified+' / '+w.total+'</strong><small>已验收 / 交付项</small></td>'+
      '<td class="'+(w.flag?'project-blocker':'ops-muted')+'">'+hold+'</td></tr>';
  }).join('');
  const table=rows?'<div class="ops-scroll"><table id="project-operations" class="ops-table project-ops"><thead><tr><th scope="col">项目</th><th scope="col">正在做什么</th><th scope="col">交付进度</th><th scope="col">阻断 / 等待</th></tr></thead><tbody>'+rows+'</tbody></table></div>':
    emptyNote('还没有项目。新建后，在项目内与主管对话并确认分组。');
  setPage('<header class="ops-head"><div><h1>项目运行</h1><p>'+global.projects.length+' 个项目</p></div>'+
    '<div class="actions"><a class="button" href="#intake">给搭档留言</a>'+button('new','新建项目','primary')+'</div></header>'+table+
    '<p class="ops-caption">实时运行状态。主管主动发布的方向和重大情况另见<a class="ops-group" href="#portfolio">主管摘要</a>。</p>','项目运行');
}
let intakeDraft='',intakeRetry=null,intakeError='',intakeBinding=null,dispatchBinding=null;
function routeLabel(binding){
  if(!binding?.model)return '仅在本机收件';
  return modelProvider(binding.provider)+' · '+binding.model+(binding.base_url?' · '+binding.base_url:'');
}
function routeNotice(held){
  return held!=null&&held!==global.partner_model?.revision?
    '<p class="talk-error" role="alert">接收设置已变更。草稿保留，发送前需核对新接收方。</p>':'';
}
function checkPartnerDraft(held,body,rebind){
  const binding=global.partner_model;
  if(held==null||held===binding?.revision)return true;
  confirmForm('发送设置变了，草稿未发出','现在的接收方：'+routeLabel(binding)+'。只保留草稿，核对后仍需手动发送。',
    '<p class="talk-note-body">'+esc(body)+'</p>','按当前设置保留草稿',()=>rebind(binding.revision));
  $('.actions [data-act="close-dialog"]',dialog).focus();
  return false;
}
let dispatchForm={mode:'create',body:'',project_ids:[],ask_model:false},dispatchSending=false,dispatchRetry=null;
const dispatchModes={overview:'查看选中的项目',create:'建独立项目草案',revision:'调整已有项目'};
function dispatchProjectView(p){
  const counts=Object.entries(p.states).map(([k,v])=>(labels[k]?.[0]??k)+' '+v).join('、')||'没有交付';
  const names=(xs)=>xs.length?xs.map(x=>esc(x.title)).join('、'):'未设';
  return '<p><strong>'+esc(p.name)+'</strong> · 项目编号 <code>'+esc(p.id)+'</code> · '+(p.status==='draft'?'未开工':'已开工')+
    '</p><p>负责：项目主管 · 分组 '+names(p.groups)+' · 阶段 '+names(p.stages)+'。</p>'+
    '<p>已审 '+p.approved+' / '+p.total+' · '+esc(counts)+'</p>'+
    (p.supervisor_summary?'<p>主管已发布摘要：'+esc(p.supervisor_summary.message)+'</p>':'<p>主管还没有发布摘要。</p>');
}
function dispatchCandidate(n,actions=true){
  const c=n.proposal;
  if(!c)return '';
  const x=c.body;
  const desc=x.kind==='create'?
    '<ol>'+x.drafts.map(d=>'<li><strong>'+esc(d.name)+'</strong><p>'+esc(d.goal)+'；有独立主管入口。</p><p>草案编号 <code>'+esc(d.project_id)+'</code></p></li>').join('')+'</ol>':
    '<p><strong>'+esc(x.project_name)+'</strong> · 项目编号 <code>'+esc(x.project_id)+'</code></p>'+
    '<p>'+esc(x.target.name)+' · V'+x.target.version+' · 交付编号 <code>'+esc(x.target.id)+'</code></p>'+
    '<p>拟修改：'+esc(x.preview.reason)+'</p><p>需要返工：'+(Object.keys(x.preview.rework).map(k=>esc(x.impact[k].name)).join('、')||'无')+
    '。等待更新：'+(x.preview.waiting.map(k=>esc(x.impact[k].name)).join('、')||'无')+
    '。保持不变：'+(x.preview.keep.map(k=>esc(x.impact[k].name)).join('、')||'无')+'；其他项目不在此范围。</p>';
  const done=c.result?.kind==='create'?'<p>已创建以下未开工草案：'+c.result.drafts.map(d=>
    '<a href="'+path('project',d.project_id)+'">'+esc(d.name)+' · 进入主管</a>').join(' / ')+'</p>':
    c.result?'<p>已进入正式改令，尚未自动确认。<a href="'+path('project',c.result.project_id,c.result.note_id)+'">打开主管和正式改令</a></p>':'';
  return '<section class="callout dispatch-plan" aria-label="全局调度预览"><h2>调度预览</h2>'+
    '<p>'+(c.source==='model'?'本机模型建议':'人工填写')+' · '+(c.result?'已人工采用':'尚未采用、未派发')+'</p>'+desc+done+
    (actions&&!c.result&&n.status==='received'?button('adopt-dispatch','审阅并采用','primary','data-note="'+esc(n.id)+'"'):'')+'</section>';
}
function renderDispatch(){
  const binding=global.partner_model;
  const modeOptions=Object.entries(dispatchModes).map(([k,v])=>'<option value="'+k+'"'+(dispatchForm.mode===k?' selected':'')+'>'+v+'</option>').join('');
  const opts=global.projects.map(pr=>'<option value="'+esc(pr.id)+'"'+(dispatchForm.project_ids.includes(pr.id)?' selected':'')+'>'+
    esc(pr.name)+' · '+esc(pr.id)+'</option>').join('');
  const partnerReady=binding?.model&&(binding.provider??'loopback')==='loopback';
  const input='<section class="talk-thread"><h2>给总搭档说你要推进什么</h2>'+modelBox(binding,'partner')+
    '<form id="dispatch-form" data-binding="'+esc(binding?.revision??0)+'">'+routeNotice(dispatchBinding)+'<label>要做的事<select name="mode">'+modeOptions+'</select></label>'+
    '<label>明确授权的已有项目（按编号）<select multiple name="project_ids" size="4"'+(dispatchForm.mode==='create'?' disabled':'')+'>'+opts+'</select></label>'+
    '<p>看摘要最多选四个；修改只能选一个。仅发送所选项目的简表，不发送组文件、完整资料和其他对话。</p>'+
    '<label>总搭档的需求<textarea name="body" rows="3" maxlength="2000" required>'+esc(dispatchForm.body)+'</textarea></label>'+
    '<label><input name="ask_model" type="checkbox" '+(partnerReady?(dispatchForm.ask_model?' checked':''):' disabled')+'>请已配置的本机模型给建议（选填）</label>'+
    '<div class="actions"><button type="submit" class="button primary"'+(dispatchSending?' disabled':'')+'>提交全局请求</button></div><p class="talk-error" role="alert" hidden></p></form></section>';
  const rows=(global.global_dispatch??[]).slice().reverse().map(n=>{
    const snap=n.scope.length?details('这次授权的项目简表',n.scope.map(dispatchProjectView).join('')):'<p>本轮未授权读取已有项目。</p>';
    return '<article class="talk-note" data-dispatch-note="'+esc(n.id)+'"><h2>'+esc(dispatchModes[n.mode])+'</h2><p class="talk-note-body">'+esc(n.body)+'</p>'+
      '<p>'+(n.status==='received'?'已登记本机原话':n.status==='interrupted'?'本机收件中断':'正在等待本机收件')+'</p>'+
      snap+showModelCall(n,null)+(n.error?'<p class="talk-error" role="alert">'+esc(n.error)+'</p>':'')+
      (n.proposal?dispatchCandidate(n):n.status==='received'&&n.mode!=='overview'?
      button('prepare-dispatch','人工拟预览','','data-note="'+esc(n.id)+'"'):'')+'</article>';
  }).join('');
  setPage(heading('工作区','全局调度','总搭档跨项目看进展、建草案、转交改令。项目仍由各自主管负责，不会越过人工确认。')+
    input+'<section><h2>调度记录</h2>'+(rows||emptyNote('暂无全局请求。'))+'</section>','全局调度',[['#home','项目运行']]);
}
function captureDispatch(form){
  const data=new FormData(form), next={mode:data.get('mode'), body:data.get('body'),
    project_ids:data.get('mode')==='create'?[]:data.getAll('project_ids'),ask_model:data.has('ask_model')};
  dispatchBinding=next.ask_model?(dispatchBinding??Number(form.dataset.binding)):null;
  dispatchForm=next;
  return next;
}
document.addEventListener('input',event=>{
  const form=event.target.closest?.('#dispatch-form');
  if(form)captureDispatch(form);
});
document.addEventListener('change',event=>{
  const form=event.target.closest?.('#dispatch-form');
  if(form){form.elements.project_ids.disabled=form.elements.mode.value==='create';captureDispatch(form);}
});
async function submitDispatch(form){
  if(dispatchSending)return;
  const snapshot=captureDispatch(form), serial=JSON.stringify(snapshot), error=$('.talk-error:last-child',form);
  if(!checkPartnerDraft(dispatchBinding,snapshot.body,v=>{dispatchBinding=v;}))return;
  const client=dispatchRetry?.serial===serial?dispatchRetry.client:crypto.randomUUID();
  dispatchRetry={serial,client};
  dispatchSending=true;$('button[type="submit"]',form).disabled=true;error.hidden=true;
  try{
    await sendSupervisorTurn('send_global_dispatch',null,null,{...snapshot,client_id:client,
      ...(snapshot.ask_model?{binding_revision:dispatchBinding}:{})});
    dispatchRetry=null;if(JSON.stringify(dispatchForm)===serial){
      dispatchForm={...dispatchForm,body:''};dispatchBinding=null;
      if(form.isConnected&&form.elements.body.value===snapshot.body)form.elements.body.value='';
    }
    toast('已登记全局请求；还未采用或派发');void refresh(true);
  }catch(e){error.textContent=e.message;error.hidden=false;void refresh(true);}
  finally{dispatchSending=false;$('button[type="submit"]',form).disabled=false;}
}
function renderIntake(){
  const running=[...cache.values()].reduce((n,p)=>n+(p.slots??[]).filter(s=>s.model_request?.status==='running').length,0);
  const background=running?'<p class="talk-local">分组正在写 '+running+' 份初稿。你可以继续留言，不会打断这些任务。</p>':'';
  const history=(global.workspace_intake??[]).map(n=>{
    const label={queued:'等本机收件',running:'正在处理本机收件',received:n.model_call?'留言已保存在本机':'已本机收件，不是模型回复',interrupted:'本机收件中断'}[n.status];
    const c=n.project?'<a class="button" href="'+path('project',n.project)+'">进入关联项目</a>':
      n.status==='received'?button('intake-draft','从这条留言建草案','','data-note="'+esc(n.id)+'"'):'';
    return '<article class="talk-note"><p class="talk-note-body">'+esc(n.body)+'</p><p class="talk-system">'+label+'</p>'+showModelCall(n,null)+'<div class="actions">'+c+'</div></article>';
  }).join('');
  const body='<section class="talk-thread scope-thread"><div class="talk-intro"><span class="token">搭</span><div><h2>搭档收件</h2><p>不需要已有项目。先记下你的原话，再由你决定是否建草案。</p></div></div>'+
    modelBox(global.partner_model,'partner')+background+
    '<div class="talk-notes">'+history+'</div><form id="intake-form" data-binding="'+esc(global.partner_model?.revision??0)+'">'+routeNotice(intakeBinding)+'<label for="intake-body">给搭档说目标</label><textarea name="body" id="intake-body" rows="3" maxlength="2000" required>'+esc(intakeDraft)+'</textarea>'+
    '<div class="actions"><button class="button primary" type="submit">'+(global.partner_model?.model?'发送给搭档':'提交本机收件')+'</button></div>'+
    '<p class="talk-error" role="alert"'+(intakeError?'':' hidden')+'>'+esc(intakeError)+'</p></form></section>';
  setPage(heading('工作室','搭档','先说你想做什么，不必先填项目表。')+body,'搭档',[['#home','项目运行']]);
}
document.addEventListener('input',event=>{
  if(event.target.id==='intake-body'){
    intakeDraft=event.target.value;
    intakeBinding=intakeDraft?(intakeBinding??Number(event.target.form.dataset.binding)):null;
    intakeError='';$('#intake-form .talk-error:last-child').hidden=true;
  }
});
async function postIntake(body,revision,repeat_of=null){
  // Keep the key independent of edits and undo. Never resubmit on a missing response.
  if(intakeRetry?.body!==body||intakeRetry.repeat_of!==repeat_of)
    intakeRetry={body,repeat_of,client_id:crypto.randomUUID()};
  const {client_id}=intakeRetry;
  const data=await submitWithLookup(
    ()=>action('send_workspace_note',null,null,null,{...intakeRetry,binding_revision:revision}),
    ()=>action('lookup_workspace_note',null,null,null,{client_id,body}));
  const receipt=data?.workspace_submit;
  if(receipt?.state==='confirm_repeat')return receipt;
  if(!['saved','found'].includes(receipt?.state))
    throw Error(noAck);
  intakeRetry=null;
  if(intakeDraft===body){intakeDraft='';intakeBinding=null;}
}
async function sendIntake(form){
  const body=new FormData(form).get('body'),btn=$('button[type="submit"]',form),error=$('.talk-error:last-child',form);
  const revision=intakeBinding??Number(form.dataset.binding);
  if(working||!checkPartnerDraft(revision,body,v=>{intakeBinding=v;intakeError='';}))return;
  btn.disabled=true;error.hidden=true;intakeError='';
  try{
    const prior=await postIntake(body,revision);
    if(prior&&form.isConnected&&intakeDraft===body){
      confirmRepeat(prior,body,global.partner_model?.model,()=>postIntake(body,revision,prior.note_id));
    }else{
      const box=$('#intake-body');
      if(!intakeDraft&&box?.value===body)box.value='';
      const caret=box&&document.activeElement===box&&intakeDraft?[box.selectionStart,box.selectionEnd]:null;
      drawAfterUpdate();
      if(caret&&!box.isConnected){const next=$('#intake-body');next.focus({preventScroll:true});next.setSelectionRange(...caret);}
    }
  }catch(e){intakeError=e.message;error.textContent=e.message;error.hidden=false;void refresh(true);}
  finally{btn.disabled=false;}
}
const audienceLabel=a=>a?.audience==='external'?'对外交付':a?.explicit?'项目内部':'项目内部（未单独设置）';
function releaseFiles(lines){
  return '<ul>'+lines.map(l=>'<li>'+esc(l.filename)+' · '+l.bytes+' 字节 · SHA-256 <code>'+esc(l.sha256)+'</code></li>').join('')+'</ul>';
}
function renderRelease(p){
  const prior=(p.confirmed_releases??[]).map(x=>'<li>已确认 SHA-256 <code>'+esc(x.archive_sha256)+'</code> '+
    button('download-confirmed-release','下载已确认的对外包','','data-release="'+esc(x.id)+'"')+'</li>').join('');
  const slots=workItems(p).filter(w=>w.delivery_kind==='business');
  const panel=slots.map(w=>{
    const a=p.release_audience?.[w.id];
    const c=w.output?.content;
    const list=a?(c.files?.length?releaseFiles(c.files.map(f=>({filename:f.path,bytes:f.size,sha256:f.sha256}))):
      releaseFiles([{filename:'正文',bytes:new TextEncoder().encode(c.text).length,sha256:c.artifact_sha256}])):'';
    return '<div class="callout"><h2><a href="'+path('work',p.id,w.id)+'">'+esc(w.title)+'</a> · V'+w.version+'</h2><p>'+
      esc(w.required?'必交':'选做')+' · '+(a?esc(audienceLabel(a)):esc(labels[shownState(w)]?.[0]??w.status)+'，不纳入对外清单')+'</p>'+list+
      (a?button('set-audience','设置本版交付范围','quiet','data-slot="'+esc(w.id)+'"'):'')+'</div>';
  }).join('');
  const count=Object.values(p.release_audience??{}).filter(x=>x.audience==='external').length;
  setPage(heading('项目工作室','对外交付','审批质量和能否对外是两回事。没有逐项明确设置的版本只留项目内部。',
    p.status==='active'&&!global.startup_health?.restored_inspection_only?button('preview-external-package','预览对外清单',count?'primary':''):'')+
    projectNav(p,'release')+'<p>当前 '+count+' 个版本已标为对外。不论必交还是选做，最终还需检查清单再下载。</p>'+
    (prior?'<section class="callout"><h2>既有确认记录</h2><ul>'+prior+'</ul></section>':'')+
    (p.status==='active'?'<div class="actions">'+button('download-project','下载项目本机核对包')+'</div>':'')+
    (panel||emptyNote('暂没有可设置的业务成品。')),'对外交付',[['#home','项目运行'],[path('project',p.id),p.name]]);
}
async function downloadDelivery(p,w=null,copy=false,mode='artifact'){
  const data=await action('prepare_delivery_export',p.id,w?.id??null,w?.version??null,w?
    {mode,scope:'local_review',sha256:w.output.content.artifact_sha256,stream:!copy}:{mode:'local_project_review',scope:'local_review',stream:true});
  return downloadBytes(data.export,copy);
}
async function downloadBytes(f,copy=false){
  if(copy){
    const bytes=Uint8Array.from(atob(f.base64),char=>char.charCodeAt(0));
    if(!navigator.clipboard)throw new Error('此环境无法访问剪贴板，请用「下载本机核对副本」');
    try{await navigator.clipboard.writeText(new TextDecoder('utf-8',{fatal:true}).decode(bytes));toast('已复制本机原文');}
    catch{throw new Error('未能访问剪贴板，请用「下载本机核对副本」');}
    return;
  }
  const a=document.createElement('a');a.href=f.download_path;a.download=f.filename;document.body.append(a);
  a.click();a.remove();
  toast('已请求下载 '+f.filename);
}
menu(false);refresh();setInterval(()=>{if(!readingState)void refresh(true);},1900);
