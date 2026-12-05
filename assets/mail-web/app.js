'use strict';
const $=id=>document.getElementById(id);
const e=(tag,cls,text)=>{const node=document.createElement(tag);if(cls)node.className=cls;if(text!==undefined)node.textContent=text;return node;};
const append=(parent,...children)=>{parent.append(...children.filter(Boolean));return parent;};
const button=(text,cls,action)=>{const b=e('button',cls,text);b.type='button';b.addEventListener('click',action);return b;};
const searchIcon='<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10" cy="10" r="6.5"/><path d="m15 15 6 6"/></svg>';
const titles={collaboration:'讨论',messages:'通信记录',wiki:'学习',agents:'成员'};
const VM=MailViewModel;
const state={learningHome:true,knowledgeMode:'domains',fieldFilters:{},page:'collaboration',selected:'',dailyEntry:'',selectedListKey:null,threadPinned:false,detail:false,query:'',messageScope:'all',wiki:'',global:true,graphTag:null,wikiOrigin:null,graphContext:false,agent:'',message:''};
const store={capabilities:null,profiles:null,status:null,knowledge:null,snapshot:null,daily:null,dailyEntry:null,threads:new Map(),threadErrors:new Map(),threadPending:new Set(),lists:new Map(),listErrors:new Map(),listPending:new Set(),errors:{},guide:null};
const documents=new Map(),documentErrors=new Map(),documentPending=new Set();
let wikiItems=[],wikiLinks=[],wikiTagLinks=[],refreshing=false,drawerRevision=0,queryTimer=0;
const date=value=>{if(!value)return '时间未记录';const d=new Date(value);return Number.isNaN(d.valueOf())?value:new Intl.DateTimeFormat('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(d);};
function badge(text,tone=''){return e('span','badge '+tone,text);}
function avatar(id){return e('span','avatar',String(id).replace(/^@/,'').slice(0,2));}
function profile(id){return (store.profiles?.profiles||[]).find(p=>VM.agent(p.id)===VM.agent(id));}
function person(id,role){const p=profile(id);return append(e('span','person'),avatar(id),append(e('span'),e('b',null,p?.title||id),e('small',null,role||p?.role||'协作参与者')));}
function toast(text){$('toast').textContent=text;$('toast').classList.add('visible');clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('toast').classList.remove('visible'),2800);}
async function getJSON(path){const response=await fetch(path,{cache:'no-store'});if(!response.ok){let detail='';try{detail=(await response.json()).error||'';}catch{}throw new Error(detail||`读取失败（${response.status}）`);}return response.json();}
function makeSearch(placeholder,action){const label=e('label','search');label.innerHTML=searchIcon;const input=e('input');input.type='search';input.name=state.page+'-search';input.autocomplete='off';input.placeholder=placeholder;input.setAttribute('aria-label',placeholder);input.value=state.query;input.addEventListener('input',ev=>{state.query=ev.target.value;action();});label.append(input);return label;}
function openDrawer(eyebrow,title,content){drawerRevision++;$('inspectorEyebrow').textContent=eyebrow;$('inspectorContent').replaceChildren(e('h2',null,title),...content);$('inspectorContent').scrollTop=0;if(!$('inspector').open)$('inspector').showModal();$('closeInspector').focus();}
function linkifyMailRefs(body){
 body.querySelectorAll('code').forEach(code=>{
  if(code.closest('pre,a,button'))return;
  const raw=code.textContent.trim();
  if(/^oks:\/\/(wiki|drafts)\//.test(raw)||/^(wiki|drafts)\/.+\.md$/.test(raw)){
   const rel=raw.replace(/^oks:\/\//,'').replace(/\/$/,'');
   if(rel.startsWith('drafts/')){const a=e('a','article-link',raw);a.href='/review?'+new URLSearchParams({draft:rel.endsWith('.md')?rel:rel+'.md',return_to:location.pathname+location.hash});code.replaceWith(a);return;}
   const exact=wikiItems.find(p=>p.path===rel||p.path===rel+'.md'||p.path.startsWith(rel+'/'));
   if(exact){code.replaceWith(button(raw,'article-link',()=>{$('inspector').close();openGraphArticle(exact);}));return;}
  }
  const cand=wikiItems.find(p=>p.kind==='candidate'&&(p.path===`drafts/${raw}.md`||p.title===raw));
  if(cand||/^[a-z0-9][a-z0-9-]{2,}$/.test(raw)&&raw.includes('candidate')){
   const draftPath=cand?cand.path:`drafts/${raw}.md`;
   const a=e('a','article-link',raw);a.href='/review?'+new URLSearchParams({draft:draftPath,return_to:location.pathname+location.hash});code.replaceWith(a);
  }
 });
 return body;
}
function safeBody(html,plain){const body=e('div','markdown-body');if(typeof html==='string')body.innerHTML=html;else body.textContent=plain||'';return linkifyMailRefs(body);}
function learningHistory(body,doc){
 const review=doc.learning_review;if(review?.review_status!=='promoted')return;
 const note=e('div','article-sub'),link=e('a',null,'查看审核记录');link.href='/review?'+new URLSearchParams({draft:review.candidate_path,...(review.revision?{revision:review.revision}:{})});note.append(link);
 if(typeof review.task_id==='string'){const task=e('a',null,'来源任务');task.href='/tasks?id='+encodeURIComponent(review.task_id);task.style.marginLeft='16px';note.append(task);}
 body.prepend(note);
 const oldStatus=e('details'),summary=e('summary',null,'提案中的旧状态说明（历史）');oldStatus.append(summary);
 for(const paragraph of [...body.querySelectorAll('p')])if(/^(?:以上仅为待审草稿(?:建议)?|由实际任务返回提出，尚未人工审核)/.test(paragraph.textContent.trim()))oldStatus.append(paragraph);
 if(oldStatus.children.length>1)body.append(oldStatus);
 const heading=[...body.querySelectorAll('h2,h3')].find(item=>item.textContent.trim()==='本次依据');
 if(heading){const evidence=e('details');evidence.append(e('summary',null,'查看产物依据'));heading.replaceWith(evidence);while(evidence.nextSibling && evidence.nextSibling!==oldStatus)evidence.append(evidence.nextSibling);}
}

function articleBody(doc,path,inReader=false){const body=safeBody(doc.body_html,doc.body);learningHistory(body,doc);if(/^H[1-6]$/.test(body.firstElementChild?.tagName)&&body.firstElementChild.textContent.trim()===doc.title?.trim())body.firstElementChild.remove();const walker=document.createTreeWalker(body,NodeFilter.SHOW_TEXT);const texts=[];while(walker.nextNode())if(!walker.currentNode.parentElement.closest('code,pre,a,button'))texts.push(walker.currentNode);texts.forEach(node=>{const matches=[...node.textContent.matchAll(/(?<!!)\[\[([^\]\n]+)\]\]/g)];if(!matches.length)return;const fragment=document.createDocumentFragment();let offset=0;matches.forEach(match=>{fragment.append(document.createTextNode(node.textContent.slice(offset,match.index)));const item=VM.resolveWikiLink(match[1],path,wikiItems);fragment.append(item?button(match[1].split('|')[1]||item.title,'article-link',()=>inReader?openWikiReader(item):openGraphArticle(item)):document.createTextNode(match[0]));offset=match.index+match[0].length;});fragment.append(document.createTextNode(node.textContent.slice(offset)));node.replaceWith(fragment);});return body;}
function issue(host,error,retry,empty='正在读取…'){const box=e('div','inline-state');box.setAttribute('role',error?'alert':'status');box.append(e('p',null,error?error.message:empty));if(error)box.append(button('重试读取','button',retry));host.append(box);return box;}
function navigate(page,detail=false){state.dailyEntry='';store.dailyEntry=null;state.page=page;state.detail=detail;state.threadPinned=detail&&!!state.selected;state.selectedListKey=null;state.query='';state.message='';const route=page==='wiki'?(state.global?(state.learningHome?'wiki':'wiki-overview'):'wiki-reader'):page+(state.threadPinned?'&thread='+encodeURIComponent(state.selected):'')+(page==='messages'&&state.messageScope==='current'?'&scope=collaboration':'');history.pushState(null,'','#'+route);render();}
function selectThread(id){state.dailyEntry='';store.dailyEntry=null;state.selected=id;state.threadPinned=false;state.selectedListKey=listKey();state.detail=true;state.message='';history.replaceState(null,'','#'+state.page+'&thread='+encodeURIComponent(id)+(state.page==='messages'&&state.messageScope==='current'?'&scope=collaboration':'')+(state.page==='messages'&&state.query?'&q='+encodeURIComponent(state.query):''));render({resetScroll:true});}
function listKey(){return (state.page==='collaboration'||state.messageScope==='current'?'collaboration':'all')+'|'+state.query.trim();}
async function loadList(key,more=false){
 if(store.listPending.has(key))return;store.listPending.add(key);store.listErrors.delete(key);
 const [filter,...query]=key.split('|');const previous=store.lists.get(key);const params=new URLSearchParams({filter,q:query.join('|'),limit:'50'});if(more&&previous?.page.next_cursor)params.set('cursor',previous.page.next_cursor);
 try{const data=await getJSON('/api/mail/overview?'+params);if(more&&previous)data.items=[...previous.items,...data.items.filter(i=>!previous.items.some(p=>p.thread_id===i.thread_id))];store.lists.set(key,data);}
 catch(error){store.listErrors.set(key,error);}finally{store.listPending.delete(key);if(['collaboration','messages'].includes(state.page)&&listKey()===key)render();}
}
async function loadThread(id){if(!id||store.threadPending.has(id))return;store.threadPending.add(id);store.threadErrors.delete(id);try{store.threads.set(id,VM.thread(await getJSON('/api/mail/thread?id='+encodeURIComponent(id))));}catch(error){store.threadErrors.set(id,error);}finally{store.threadPending.delete(id);if(state.selected===id&&['collaboration','messages'].includes(state.page))render();}}
function getThread(id){if(!store.threads.has(id)&&!store.threadPending.has(id)&&!store.threadErrors.has(id))void loadThread(id);return store.threads.get(id);}
function currentData(){const key=listKey();if(!store.lists.has(key)&&!store.listPending.has(key)&&!store.listErrors.has(key))void loadList(key);return store.lists.get(key);}
function copyReplyCommand(threadId){
 const cmd=`oks mail reply ${threadId} -b "在此填写回复内容"`;
 Promise.resolve(navigator.clipboard?.writeText(cmd)).then(()=>toast('已复制终端回复命令：'+cmd)).catch(()=>openDrawer('终端协作命令','复制回复命令',[e('p',null,'在终端或交给 Agent 执行以下命令即可回复此线程：'),e('pre',null,cmd)]));
}
function showMailGuide(){
 const root=store.capabilities?.knowledge_base||'<知识库路径>';
 openDrawer('通信面板模式说明','只读观察面 · 命令移交',[
  e('p',null,'为防止浏览器误触发业务写入，本通信面板保持零写操作审计视图；发信、回复与已读回执均通过 CLI 或宿主 Agent Skill 完成：'),
  e('h3',null,'发送新消息'),
  e('pre',null,`oks mail send --to @agent -t "标题" -b "内容"`),
  e('h3',null,'回复当前线程'),
  e('pre',null,state.selected?`oks mail reply ${state.selected} -b "回复内容"`:`oks mail reply <thread_id> -b "回复内容"`),
  e('h3',null,'启用草稿审核与目标编辑服务'),
  e('pre',null,`oks mail serve --path "${root}" --local-review --local-edit`)
 ]);
}
function openEvent(event){
 const meta=e('div','drawer-meta',`${event.actor} → ${(event.to||[]).join('、')} · ${date(event.timestamp)}`);
 const content=[meta,badge(VM.labels[event.type]||event.type,event.type==='blocked'?'amber':''),safeBody(event.body_html,event.body)];
 if(event.reply_to)content.push(e('p',null,'显式回复：'+event.reply_to));
 (event.evidence_refs||[]).forEach(ref=>content.push(evidenceButton(ref)));
 const actions=e('div','graph-node-actions');
 if(state.selected)actions.append(button('复制回复命令','button',()=>copyReplyCommand(state.selected)));
 actions.append(button('打开这段通信 →','text-button',()=>{$('inspector').close();state.messageScope='current';navigate('messages',true);state.message=event.id;render();}));
 content.push(actions);
 const idDetails=append(e('details','secondary-records'),e('summary',null,'记录依据 ID'),e('pre',null,event.id));
 content.push(idDetails);
 openDrawer('协作事实 / '+(VM.labels[event.type]||event.type),event.title||'原始消息',content);
}
function evidenceButton(ref){return button(ref.path||ref.url||'来源记录','text-button message-evidence',()=>{const item=VM.resolveKnowledgeRef(ref,wikiItems);if(item)openGraphArticle(item);else if(/^(wiki|drafts)\/.+\.md$/.test(ref.path||''))openGraphArticle({id:ref.path,path:ref.path,title:ref.path,tags:[]});else openDrawer('来源依据','引用记录',[e('pre',null,JSON.stringify(ref,null,2))]);});}
function buildList(title,placeholder){const pane=e('aside','list-pane');pane.append(append(e('div','list-toolbar'),append(e('div','list-heading'),e('strong',null,title),e('span','count','…')),makeSearch(placeholder,()=>{state.threadPinned=false;state.detail=false;state.message='';state.selectedListKey=null;clearTimeout(queryTimer);const key=listKey();queryTimer=setTimeout(()=>{if(listKey()===key)render();},240);})),e('div','list-scroll'));return pane;}
function threadSelectionNote(data){if(!data||!state.selected||data.items.some(row=>row.thread_id===state.selected))return null;return e('p','selection-notice',state.threadPinned?'当前通信来自直接链接，不在当前列表结果中。':'当前通信尚未出现在已加载的分页中。');}
function renderThreadList(pane,data){
 const rows=pane.querySelector('.list-scroll'),key=listKey(),error=store.listErrors.get(key);pane.querySelector('.count').textContent=data?String(data.counts.matched):'…';
 const changed=state.selectedListKey!==key;state.selected=VM.threadSelection(data,state.selected,{changed,pinned:state.threadPinned});if(!state.selected)state.detail=false;if(data){state.selectedListKey=key;if(!state.threadPinned)history.replaceState(null,'','#'+state.page+(state.selected?'&thread='+encodeURIComponent(state.selected):'')+(state.page==='messages'&&state.messageScope==='current'?'&scope=collaboration':'')+(state.page==='messages'&&state.query?'&q='+encodeURIComponent(state.query):''));}
 if(error)issue(rows,error,()=>loadList(key));if(!data){if(!error)issue(rows,null);return;}
 if(!data.items.length){
  const empty=issue(rows,null,null,state.query?'没有匹配的记录。':state.page==='collaboration'?'当前知识库还没有交接消息。':'暂无消息。');
  if(state.page==='collaboration'&&!state.query){const tasks=e('a','button mobile-back','去目标查看任务进度');tasks.href='/tasks';empty.append(tasks);}
  return;
 }
 let group='';data.items.map(VM.overview).forEach(c=>{const label=state.page==='collaboration'&&['blocked','review_request'].includes(c.latest.record_kind)?'需要关注':'最近更新';if(state.page==='collaboration'&&group!==label){rows.append(e('div','group-label',label));group=label;}
  const row=button('','collab-row'+(state.selected===c.id?' selected':''),()=>selectThread(c.id));row.setAttribute('aria-pressed',String(state.selected===c.id));row.append(e('strong',null,c.title),e('p',null,c.change),append(e('div','row-meta'),e('i','dot '+c.tone),e('span',null,state.page==='messages'?c.message_count+' 条消息':c.status),e('time',null,date(c.last_at))));rows.append(row);
 });
 if(data.page.has_more)rows.append(button(store.listPending.has(key)?'正在读取…':'加载更多 · 已显示 '+data.items.length,'button load-more',()=>loadList(key,true)));
}
function renderCollaboration(){
 const split=e('div','split'+(state.detail?' detail-open':'')),pane=buildList('讨论记录','搜索讨论记录'),scroll=e('section','content-scroll');split.append(pane,scroll);$('main').append(split);
 if(store.daily?.entries?.length){const section=e('section','daily-thread-links');section.append(e('h2',null,'最近日常记录'));for(const item of store.daily.entries.slice(0,8)){const a=e('a','daily-thread-link');a.href='#collaboration&entry='+encodeURIComponent(item.id);const statuses={pending:'待处理',processing:'处理中',drafted:'待审建议已生成',failed:'处理失败',skipped:'未生成建议'};a.append(e('strong',null,item.title||'日常记录'),e('small',null,`${item.role==='user'?'你':item.role==='assistant'?'Agent':'资料'} · ${statuses[item.learning_status]||'已记录'}`));a.addEventListener('click',ev=>{ev.preventDefault();state.dailyEntry=item.id;store.dailyEntry=null;history.pushState(null,'',a.href);render({resetScroll:true});void loadDailyEntry(item.id);});section.append(a);}pane.append(section);}
 if(state.dailyEntry){split.classList.add('detail-open');renderDailyEntry(scroll);return;}
 const data=currentData();renderThreadList(pane,data);split.classList.toggle('detail-open',state.detail);
 pane.append(append(e('div','list-footer'),e('span',null,'按交接、确认和结果查看进展'),button('查看全部消息 →','text-button',()=>{state.messageScope='all';navigate('messages');})));
 if(!state.selected){
  if(store.daily?.entries?.length&&window.matchMedia('(min-width:761px)').matches){const item=store.daily.entries[0];state.dailyEntry=item.id;store.dailyEntry=null;renderDailyEntry(scroll);return;}
  if(data&&!data.items.length&&!state.query){
   const empty=e('div','collab-content');empty.append(e('p','meta-line','讨论 / 沟通与交接'),e('h2',null,'这里还没有交接记录'),e('p','purpose','这里显示当前知识库中通过 OKS 发送的交接、回复和结果。任务进度可以在「目标」中查看。'));
   const tasks=e('a','button','去目标查看任务');tasks.href='/tasks';empty.append(tasks,button('查看全部消息','text-button',()=>{state.messageScope='all';navigate('messages');}));scroll.append(empty);
  }else issue(scroll,null,null,data?'选择一段讨论查看内容。':'正在读取讨论…');
  return;
 }
 const c=getThread(state.selected),error=store.threadErrors.get(state.selected);if(error)issue(scroll,error,()=>loadThread(state.selected));if(!c){if(!error)issue(scroll,null);return;}
 const content=e('div','collab-content');scroll.append(content);append(content,button('← 返回协作列表','mobile-back',()=>{state.detail=false;render();}),threadSelectionNote(data),e('div','meta-line','本机可见协作 / '+c.messages.length+' 条消息'));
 const status=VM.overview({latest:c.latest||{}});content.append(append(e('div','heading-row'),e('h2',null,c.title),badge(VM.labels[c.latest?.type]||'通信记录',status.tone)),e('p','purpose',c.purpose));
 const chain=e('div','handoff-chain');const handoff=(c.observation?.handoffs||[]).at(-1);if(handoff){chain.append(person(handoff.from,'交接发起'),e('span','chain-arrow','→'));const recipients=e('div','chain-recipients');(handoff.recipients||[]).forEach(r=>{const entry=e('div');entry.append(person(r.agent_id),e('p','side-copy',VM.receiptFact(r).label));const replies=r.reply_message_ids||[];entry.append(e('p','side-copy',replies.length?'已有直接回复 · '+replies.length+' 条':'未见直接回复'));replies.forEach((id,index)=>{const reply=c.messages.find(m=>m.id===id);if(reply)entry.append(append(e('div'),button('回复 '+(index+1)+' · '+(VM.labels[reply.type]||'消息'),'text-button',()=>openEvent(reply))));});recipients.append(entry);});chain.append(recipients);}else [...new Set(c.messages.flatMap(m=>[m.actor,...m.to]))].slice(0,6).forEach(id=>chain.append(person(id)));content.append(chain);
 const a=c.attention,attention=e('section','attention '+a.tone);attention.append(e('div','attention-top',a.label),e('h3',null,a.title),e('p',null,a.copy));
 if(a.event?.body){const excerpt=safeBody(a.event.body_html,a.event.body);excerpt.style.marginTop='10px';attention.append(excerpt);}
 const attActions=e('div','graph-node-actions');attActions.style.display='flex';attActions.style.gap='12px';attActions.style.flexWrap='wrap';
 attActions.append(button('复制回复命令','text-button',()=>copyReplyCommand(c.thread_id||state.selected)));
 if(a.event)attActions.append(button('查看原始记录 ↗','text-button',()=>openEvent(a.event)));
 attention.append(append(e('div','attention-bottom'),e('span',null,'下一步以明确记录为准'),attActions));content.append(attention);
 content.append(append(e('div','section-head'),e('h3',null,'关键进展'),e('span',null,c.events.length+' 条明确记录')));
 const list=e('ol','events');c.events.forEach(event=>{const tone=event.type==='blocked'?'amber':['result','handoff'].includes(event.type)?'blue':'';const li=e('li','event');li.append(e('i','event-dot '+tone));const row=button('','',()=>openEvent(event));row.append(append(e('span'),e('strong','event-title',event.title||VM.labels[event.type]),e('span','event-copy',VM.labels[event.type]+' · '+(event.to||[]).join('、'))),e('span','event-side',event.actor+'\n'+date(event.timestamp)),e('span','chevron','›'));li.append(row);list.append(li);});content.append(list);
 const history=append(e('details','secondary-records'),e('summary',null,'其他通信记录 · '+c.history.length+' 条'));c.history.forEach(m=>history.append(button(`${date(m.timestamp)} ${m.actor} · ${m.title||'消息'}`,'side-link',()=>openEvent(m))));history.append(button('进入通信记录阅读原文 →','text-button',()=>{state.messageScope='current';navigate('messages',true);}));content.append(history);
 if(c.blockers.length){const facts=append(e('details','secondary-records'),e('summary',null,'历史阻塞依据 · '+c.blockers.length+' 条'));c.blockers.forEach(b=>{const cleanSummary=String(b.summary||'').replace(/`([^`]+)`/g,'「$1」').replace(/\s+/g,' ').trim();facts.append(e('p',null,cleanSummary+' · '+b.note));});content.append(facts);}
 const knowledge=VM.knowledgeRefs(c.refs,wikiItems);if(knowledge.length){const refs=append(e('details','secondary-records'),e('summary',null,'关联知识 · '+knowledge.length+' 篇'));knowledge.forEach(r=>{const link=evidenceButton(r);link.classList.add('side-link');link.textContent=wikiItems.find(p=>p.path===r.path)?.title||r.path;refs.append(link);});content.append(refs);}
 content.append(append(e('div','content-footer'),e('span',null,'最近记录 '+date(c.latest?.timestamp)+' · 回执不等于完成'),button('查看关联知识 →','text-button',()=>{if(knowledge[0]){const item=wikiItems.find(p=>p.path===knowledge[0].path);if(item)openWikiReader(item);else evidenceButton(knowledge[0]).click();}else {state.global=true;navigate('wiki');}})));
}
async function loadDailyEntry(id){
 if(state.dailyEntry!==id)return;
 store.dailyEntry=null;
 try{const data=await getJSON('/api/daily/entry?id='+encodeURIComponent(id));if(state.dailyEntry===id)store.dailyEntry=data;}
 catch(error){if(state.dailyEntry===id)store.dailyEntry={error:error.message};}
 if(state.dailyEntry===id&&state.page==='collaboration')render();
}
function renderDailyEntry(host){
 const item=store.dailyEntry;
 if(!item){host.append(e('p','inline-state','正在读取这条日常记录…'));void loadDailyEntry(state.dailyEntry);return;}
 const box=e('article','collab-content daily-reading');
 box.append(button('← 返回讨论','mobile-back',()=>{state.dailyEntry='';store.dailyEntry=null;history.replaceState(null,'','#collaboration');render();}),e('p','meta-line','讨论 / 已连接来源的日常记录'));
 if(item.error){box.append(e('p','inline-state',item.error));host.append(box);return;}
 const status={pending:'等待处理',processing:'处理中',drafted:'已生成待审建议',failed:'处理失败',skipped:'未生成建议'}[item.learning_status]||'状态未知';
 box.append(e('h2',null,item.title||'日常记录'),e('p','purpose',`${item.role==='user'?'用户消息':item.role==='assistant'?'Agent 回复':'读取的资料'} · 采集于 ${date(item.captured_at)} · ${status}`));
 if(item.learning_error)box.append(e('p','daily-error',item.learning_error));
 if(item.draft_path){const link=e('a','button','查看待审建议 →');link.href='/review?'+new URLSearchParams({draft:item.draft_path,return_to:'/#collaboration&entry='+item.id});box.append(link);}
 box.append(e('h3',null,'记录摘录'),e('pre','daily-excerpt',item.text||'没有可显示的摘录'));
 const details=append(e('details','secondary-records'),e('summary',null,'采集来源与 Raw 路径'));
 details.append(e('p',null,`${item.host||'来源'} · ${item.workspace||''} · ${item.session_id||''}`),e('code','daily-path',item.raw_path||item.content_path||'路径未返回'),e('p','side-copy','这是采集到的原文摘录；采集、读取和建议都不代表知识已确认。'));
 box.append(details);host.append(box);
}

function receiptDetails(message,c){
 const details=append(e('details','message-receipts'),e('summary',null,'投递与回执依据'));
 const handoff=(c.observation?.handoffs||[]).find(h=>h.message_id===message.id);
 const recipients=handoff?.recipients||message.deliveries||[];
 if(!recipients.length)details.append(e('p','side-copy','当前消息暂无独立会话回执记录。'));
 recipients.forEach(r=>{const sessions=r.sessions||[];const label=VM.receiptFact(r).label;details.append(e('p',null,`${r.agent_id} · ${label}`));sessions.forEach(s=>details.append(e('small','receipt-session',`${s.session_id||'未命名会话'} / ${s.machine_id||'Host 未记录'} · ${date(s.acknowledged_at||s.delivered_at||s.injected_at)}`)));});
 details.append(e('p','side-copy','回执仅说明呈现或读取；不表示执行、完成或当前在线。'));return details;
}
function renderMessages(){
 const split=e('div','split'+(state.detail?' detail-open':'')),pane=buildList('通信记录','搜索通信记录'),scroll=e('section','content-scroll');const tabs=e('div','inline-tabs');tabs.setAttribute('role','group');tabs.setAttribute('aria-label','通信范围');['all','current'].forEach(scope=>{const tab=button(scope==='current'?'仅协作通信':'全部通信',state.messageScope===scope?'active':'',()=>{state.messageScope=scope;state.threadPinned=false;state.selectedListKey=null;state.query='';state.message='';state.detail=false;render();});tab.setAttribute('aria-pressed',String(state.messageScope===scope));tabs.append(tab);});pane.querySelector('.list-toolbar').append(tabs);split.append(pane,scroll);$('main').append(split);const data=currentData();renderThreadList(pane,data);split.classList.toggle('detail-open',state.detail);
 pane.append(e('div','list-footer',(state.messageScope==='all'?'检索全部可见通信':'仅检索含明确协作记录的通信')+' · 阅读不会标记已读'));
 if(!state.selected){issue(scroll,null,null,data?'选择一段通信阅读原文。':'正在读取通信…');return;}
 const c=getThread(state.selected),error=store.threadErrors.get(state.selected);if(error)issue(scroll,error,()=>loadThread(state.selected));if(!c){if(!error)issue(scroll,null);return;}
 const headActions=e('div');headActions.style.display='flex';headActions.style.gap='12px';headActions.append(button('复制回复命令','text-button',()=>copyReplyCommand(c.thread_id||state.selected)));if(c.events.length)headActions.append(button('协作主线 ↗','text-button',()=>navigate('collaboration',true)));
 const box=e('div','messages-content');append(box,button('← 返回通信列表','mobile-back',()=>{state.detail=false;render();}),threadSelectionNote(data),append(e('div','heading-row'),e('h2',null,c.title),headActions),e('p','purpose','完整消息与逐人回执按时间保留。'));
 c.messages.forEach(m=>{const article=e('article','message');article.id=m.id;article.append(append(e('header','message-meta'),avatar(m.actor),e('strong',null,m.actor),badge(VM.labels[m.type]||m.type),e('time',null,date(m.timestamp))),e('p','message-recipients','发给 '+(m.to||[]).join('、')));if(m.title&&m.title!==c.title)article.append(e('h3','message-title',m.title));article.append(safeBody(m.body_html,m.body));if(m.reply_to)article.append(button('回复依据 ↗','text-button',()=>{const target=$(m.reply_to);if(target)target.scrollIntoView({block:'start',behavior:'smooth'});else toast('回复目标不在当前可见记录中');}));(m.evidence_refs||[]).forEach(ref=>article.append(evidenceButton(ref)));article.append(receiptDetails(m,c));box.append(article);});scroll.append(box);
 if(state.message){const id=state.message;requestAnimationFrame(()=>$(id)?.scrollIntoView({block:'start'}));}
}
function openKnowledgeRelation(edge){
 const typeLabel=edge.type==='shared_tag'?'同标签关联':edge.type_label||'知识关系';
 const content=[];
 const claims=edge.claims?.length?edge.claims:(edge.declared_by||[]).map(id=>({from:id,to:id===edge.from?edge.to:edge.from,source:(edge.sources||[]).join('；')}));
 claims.forEach(claim=>{
  const section=e('section','side-block');
  for(const [label,id] of [['声明条目',claim.from],['指向条目',claim.to]]){
   const item=wikiItems.find(p=>p.id===id);section.append(e('h3',null,label),item?button(item.title,'side-link',()=>openGraphArticle(item)):e('p',null,id),e('div','drawer-path',id));
  }
  section.append(e('p','side-copy','声明来源：'+claim.source));if(claim.raw_type)section.append(e('p','side-copy','关系类型：'+claim.raw_type));if(claim.note)section.append(e('p',null,claim.note));content.push(section);
 });
 if(!claims.length)content.push(e('p',null,(edge.sources||[]).join('；')));
 openDrawer('关系声明',typeLabel,content);
}
function knowledgeRelationIssues(item){
 const issues=(item.relations||[]).filter(r=>r.source?.startsWith('frontmatter ')&&(!r.resolved||r.type==='unknown'));
 if(!issues.length)return null;
 const details=append(e('details','secondary-records'),e('summary',null,'关系待核对 · '+issues.length+' 条'));
 issues.forEach(r=>{const reason=!r.resolved?(r.resolution==='ambiguous'?'目标有歧义（未连线）':'目标未找到（未连线）'):'关系类型未识别';details.append(e('p',null,(r.type==='unknown'?r.raw_type:r.type_label)+' → '+r.target+' · '+reason),e('small','side-copy','声明来源：'+item.path+' · '+r.source));});
 return details;
}
function markdownCopyButton(doc){const copy=button(doc.markdown_truncated?'原文件超出复制上限':'复制 Markdown','button',async()=>{try{await navigator.clipboard.writeText(doc.markdown);toast('已复制原始 Markdown、标签与元数据');}catch{toast('浏览器未允许复制，可从原文中手动复制');}});copy.disabled=!!doc.markdown_truncated;return copy;}
async function openGraphArticle(item,{raw=false}={}){
 selectKnowledge(item);
 const loading=e('div');openDrawer(raw?'原始 Markdown':'知识预览',item.title,[loading]);const revision=drawerRevision;issue(loading,null);
 try{const doc=await getJSON('/api/mail/memory/item?'+new URLSearchParams({path:item.path,full:'1'}));if(revision!==drawerRevision||!$('inspector').open)return;
  item={...item,...wikiItems.find(p=>p.path===doc.path),...doc,id:doc.path,path:doc.path};
  const kind=item.kind_label||doc.kind_label||'知识条目',review=item.review?.label||doc.review?.label||'审核记录以文件为准';
  const content=[e('h2',null,doc.title||item.title),e('div','drawer-meta',kind.includes(review)?kind:kind+' · '+review)];
  if(raw){content.push(e('div','drawer-path',item.path),append(e('div','graph-node-actions'),markdownCopyButton(doc),button('查看正文预览','button',()=>openGraphArticle(item))),e('pre','raw-markdown',doc.markdown));if(doc.markdown_truncated)content.push(e('p','candidate-note','原始 Markdown 超过单次读取上限，当前仅显示部分内容。'));$('inspectorContent').replaceChildren(...content);$('inspectorContent').scrollTop=0;return;}
  const overview=e('section','node-overview');overview.append(e('h3',null,'内容摘要'),e('p',null,item.summary||doc.summary||'尚无摘要'),e('h3',null,'内容标签'));
  const tags=e('div','tag-chips');getWikiTags(item).forEach(tag=>tags.append(item.isSkill?e('span','tag-chip','#'+tag):button('#'+tag,'tag-chip',()=>{$('inspector').close();goTagGraph(tag);})));overview.append(tags);content.push(overview,articleBody(doc,item.path));
  if(doc.truncated)content.push(e('p','candidate-note','正文超过单次阅读上限，当前显示前 1,000,000 字符。完整内容请查看知识文件。'));
  const relationIssues=knowledgeRelationIssues(item);if(relationIssues)content.push(relationIssues);
  const related=wikiLinks.filter(l=>l.from===item.id||l.to===item.id);if(related.length){const refs=append(e('details','secondary-records'),e('summary',null,'显式关系与双向链接 · '+related.length+' 条'));related.forEach(link=>{const other=wikiItems.find(p=>p.id===(link.from===item.id?link.to:link.from));if(other)refs.append(button(other.title+' · '+(link.type_label||'内部链接'),'side-link',()=>openGraphArticle(other)));refs.append(e('small','side-copy',(link.sources||[]).join('；')));});content.push(refs);}
  content.push(itemWorkerFacts(item),e('h3',null,'知识文件'),e('div','drawer-path',item.path));const actions=e('div','graph-node-actions');const copy=button(doc.markdown_truncated?'原文件超出复制上限':'复制 Markdown','button',async()=>{try{await navigator.clipboard.writeText(doc.markdown);toast('已复制原始 Markdown、标签与元数据');}catch{toast('浏览器未允许复制，可展开原始 Markdown 手动复制');}});copy.disabled=!!doc.markdown_truncated;actions.append(copy);const original=e('a','button','新窗口阅读 ↗');original.href='/api/mail/wiki-page?'+new URLSearchParams({path:item.path,return_to:'/'+KnowledgeNavigation.readerHash(item,knowledgeOrigin(item))});original.target='_blank';original.rel='noopener noreferrer';actions.append(original,button('展开阅读 →','button',()=>{$('inspector').close();openWikiReader(item);}));content.push(actions);const format=append(e('details','secondary-records'),e('summary',null,'查看原始 Markdown 与标签'));format.addEventListener('toggle',()=>{if(format.open&&!format.querySelector('pre'))format.append(e('pre',null,doc.markdown));});content.push(format);$('inspectorContent').replaceChildren(...content);
 }catch(error){if(revision===drawerRevision&&$('inspector').open){loading.replaceChildren();issue(loading,error,()=>openGraphArticle(item,{raw}));}}
}
function openWikiReader(item){state.learningHome=false;let origin=knowledgeOrigin(item);if(item.isMaterial||origin.knowledgeMode==='materials'||origin.graphTag.startsWith('skills:')!==item.isSkill)origin=KnowledgeNavigation.defaultOrigin(item);if(state.page==='wiki'&&state.global&&state.graphTag)history.replaceState(null,'',KnowledgeNavigation.graphHash(origin,item.id));state.wikiOrigin=origin;state.page='wiki';state.wiki=item.id;state.global=false;state.graphTag=null;state.query='';history.pushState(null,'',KnowledgeNavigation.readerHash(item,origin));render({resetScroll:true});}
async function loadDocument(path){if(documentPending.has(path))return;documentPending.add(path);documentErrors.delete(path);try{documents.set(path,await getJSON('/api/mail/memory/item?'+new URLSearchParams({path,full:'1'})));}catch(error){documentErrors.set(path,error);}finally{documentPending.delete(path);if(state.page==='wiki'&&!state.global&&state.wiki===path)render();}}
function localGraph(item){
 const neighbors=wikiItems.filter(p=>!p.isMaterial&&wikiLinks.some(l=>(l.from===item.id&&l.to===p.id)||(l.to===item.id&&l.from===p.id)));const ns='http://www.w3.org/2000/svg';const svg=document.createElementNS(ns,'svg');svg.setAttribute('viewBox','0 0 240 185');svg.classList.add('local-graph');svg.setAttribute('role','group');svg.setAttribute('aria-label','当前知识的一跳关联图');const slots=[[54,40],[188,49],[175,135],[54,140]];
 const nodes=[[item,115,86],...neighbors.slice(0,4).map((p,i)=>[p,...slots[i]])];nodes.slice(1).forEach(([,x,y])=>{const line=document.createElementNS(ns,'line');for(const[k,v]of Object.entries({x1:115,y1:86,x2:x,y2:y}))line.setAttribute(k,v);svg.append(line);});nodes.forEach(([p,x,y])=>{const a=document.createElementNS(ns,'a');a.setAttribute('href','#wiki-reader&path='+encodeURIComponent(p.id));a.setAttribute('aria-label','阅读 '+p.title);a.addEventListener('click',event=>{event.preventDefault();openWikiReader(p);});const circle=document.createElementNS(ns,'circle');for(const[k,v]of Object.entries({cx:x,cy:y,r:p.id===item.id?7:4.5}))circle.setAttribute(k,v);if(p.id===item.id)circle.classList.add('center');const label=document.createElementNS(ns,'text');label.setAttribute('x',x);label.setAttribute('y',y+19);label.setAttribute('text-anchor','middle');label.textContent=VM.short(p.title,9);const title=document.createElementNS(ns,'title');title.textContent=p.title;a.append(circle,label,title);svg.append(a);});
 return append(e('div'),svg,e('p','local-legend','一跳关系 · 图中 '+Math.min(4,neighbors.length)+' / '+neighbors.length+' 篇关联知识'));
}
function relatedSourceItems(item){
 const section=e('section','side-block source-attachments');const ids=new Set(wikiLinks.filter(l=>l.from===item.id||l.to===item.id).map(l=>l.from===item.id?l.to:l.from));const related=wikiItems.filter(p=>ids.has(p.id)&&(item.isMaterial?!p.isMaterial:p.isMaterial));
 if(related.length){section.append(e('h3',null,item.isMaterial?'关联知识正文':'配图与来源资料'));related.forEach(p=>section.append(button(p.title+' →','side-link',()=>openWikiReader(p))));section.append(e('p','side-copy','依据文件中的显式关系；资料不代表已审核的知识。'));}return section;
}
function renderWikiReader(host=$('main')){
 const item=wikiItems.find(p=>p.id===state.wiki)||(!state.wiki?wikiItems[0]:null);if(!item){issue(host,null,null,'当前可见知识中未找到这个条目。');host.append(button('← 返回分类总览','button',()=>goTagOverview()));return;}state.wiki=item.id;if(!state.wikiOrigin)state.wikiOrigin=KnowledgeNavigation.defaultOrigin(item);
 const layout=e('div','wiki-layout'),tree=e('aside','wiki-tree'),treeItems=e('div'),scroll=e('section','wiki-reading');tree.append(makeSearch('搜索知识条目',fill),button(item.isMaterial?'← 返回资料':'← 返回图谱','button',returnKnowledgeGraph),treeItems);layout.append(tree,scroll);host.append(layout);
 function fill(){treeItems.replaceChildren();const groups=knowledgeReadingGroups(item);groups.forEach(group=>{const points=group.items.filter(p=>[p.title,...p.tags].join(' ').toLocaleLowerCase().includes(state.query.toLocaleLowerCase()));if(!points.length)return;treeItems.append(append(e('div','tree-domain'),e('strong',null,group.label),e('span',null,String(points.length))));points.forEach(p=>treeItems.append(button(p.title,'tree-item'+(p.id===item.id?' active':''),()=>openWikiReader(p))));});}fill();
 const grid=e('div','wiki-reading-grid'),article=e('article','article'),mobile=e('div','tree-mobile-tools'),select=e('select');select.setAttribute('aria-label','选择知识条目');knowledgeReadingGroups(item).flatMap(g=>g.items).forEach(p=>{const option=e('option',null,p.title);option.value=p.id;option.selected=p.id===item.id;select.append(option);});select.onchange=()=>openWikiReader(wikiItems.find(p=>p.id===select.value));mobile.append(select,button(item.isMaterial?'返回资料':'返回图谱','button',returnKnowledgeGraph));article.append(mobile,e('div','meta-line',item.isMaterial?'来源资料 · 机器提取':item.knowledgeDomains.map(d=>d.label).join(' / ')),e('h2',null,item.title),append(e('div','article-sub'),badge(item.isMaterial?'提取资料，非知识审核':item.review?.label||'审核记录未知',item.kind==='candidate'?'amber':item.reviewed?'green':''),e('span',null,'更新于 '+date(item.updated_at))),e('p','lead',item.summary));if(item.kind==='candidate')article.append(e('div','candidate-note','Candidate · 候选草稿，待人工审核。'));
 article.append(itemWorkerFacts(item),relatedSourceItems(item));const doc=documents.get(item.path);if(documentErrors.has(item.path))issue(article,documentErrors.get(item.path),()=>loadDocument(item.path));if(!doc){if(!documentPending.has(item.path)&&!documentErrors.has(item.path))void loadDocument(item.path);if(!documentErrors.has(item.path))issue(article,null);}else{const body=articleBody(doc,item.path,true);if(doc.learning_review)article.querySelector('.lead')?.remove();const first=body.querySelector('p');if(first&&first.textContent.replace(/\s/g,'')===item.summary.replace(/\s/g,''))article.querySelector('.lead')?.remove();article.append(body);if(doc.truncated)article.append(e('p','candidate-note','正文超过单次阅读上限，当前显示前 1,000,000 字符。'));article.append(e('h3',null,'来源与依据'));const sourceFields=Object.fromEntries(Object.entries(doc.metadata||{}).filter(([k])=>/^(sources?|source_refs|raw_refs|derived_from|evidence_refs)$/.test(k)));article.append(Object.keys(sourceFields).length?e('pre','reader-sources',JSON.stringify(sourceFields,null,2)):e('p','side-copy','该文件未声明额外来源字段。'));article.append(append(e('div','content-footer'),e('span',null,item.path),button('查看原始 Markdown →','text-button',()=>openGraphArticle(item,{raw:true}))));}
 const side=e('aside','knowledge-side'),local=e('section','side-block');local.append(append(e('div','side-head'),e('strong',null,'局部关系'),button('图谱 ↗','',returnKnowledgeGraph)),localGraph(item));if(!item.isMaterial)side.append(local);const relationIssues=knowledgeRelationIssues(item);if(relationIssues)side.append(relationIssues);
 const backlinks=e('section','side-block');backlinks.append(e('h3',null,item.isMaterial?'引用此资料的知识':'引用此条目的知识'));const back=wikiLinks.filter(l=>(l.from===item.id||l.to===item.id)&&(l.declared_by||[]).some(id=>id!==item.id));const seen=new Set();back.forEach(link=>{const other=wikiItems.find(p=>p.id===(link.from===item.id?link.to:link.from));if(other&&!seen.has(other.id)){seen.add(other.id);backlinks.append(button(other.title,'side-link',()=>openWikiReader(other)));}});backlinks.append(e('p','side-copy',back.length?'依据文件中的显式声明展示。':'当前未记录反向引用。'));side.append(backlinks);
 const collab=e('section','side-block');collab.append(e('h3',null,'关联协作'));let linked=0;store.threads.forEach(c=>{if(c.refs.some(ref=>ref.path===item.path)){linked++;collab.append(button(c.title+' ↗','side-link',()=>{state.selected=c.thread_id;navigate('collaboration',true);}));}});collab.append(e('p','side-copy',linked?'来源：已读取消息中的条目引用':'已读取通信中未见对本条目的显式引用。'));side.append(collab);grid.append(article,side);scroll.append(grid);
}
function renderLearningHome(host){
 const body=e('section','learning-home'),head=e('header','learning-intro');
 head.append(e('p','meta-line','学习 / 知识与方法'),e('h2',null,'知识与方法'),e('p',null,'经确认的经验留在知识库中。Skill 是其中可复用的方法，也从查询开始。'));
 const actions=e('nav','learning-actions');actions.setAttribute('aria-label','学习操作');
 for(const [title,href]of[['查询知识与方法','/start#query'],['审核建议','/review'],['个人方法','/versions']]){const link=e('a','button',title);link.href=href;actions.append(link);}head.append(actions);body.append(head);
 const reviewed=wikiItems.filter(item=>!item.isMaterial&&item.kind!=='candidate'&&item.reviewed&&item.status==='active');
 const list=e('section','learning-list');list.append(e('h3',null,'已确认的知识'),makeSearch('查找已确认的知识与方法',fill));body.append(list);const rows=e('div');list.append(rows);
 function fill(){rows.replaceChildren();const q=state.query.trim().toLocaleLowerCase(),matches=reviewed.filter(item=>[item.title,item.summary,...item.tags].join(' ').toLocaleLowerCase().includes(q));
  for(const item of matches.slice(0,30)){const row=button('','learning-row',()=>openWikiReader(item));row.append(e('span','learning-kind',item.isSkill?'方法 · Skill':'知识'),e('strong',null,item.title),e('p',null,VM.short(item.summary||'阅读正文与来源',150)),e('span','learning-open','阅读 →'));rows.append(row);}
  if(!matches.length)rows.append(e('p','empty',q?'没有匹配的已确认知识。':'还没有已确认的知识。工作产生经验后，先到学习审核决定是否留下。'));
  if(matches.length>30)rows.append(e('p','side-copy','显示前30条，可继续缩小查找范围。'));}
 fill();const pending=wikiItems.filter(item=>item.kind==='candidate'&&!item.isMaterial),note=e('p','learning-pending');
 note.append(document.createTextNode(pending.length?'当前可见 '+pending.length+' 条待审建议。':'待审建议单独保存。'),document.createTextNode(' 审核通过前不算已确认知识。'));body.append(note);
 const browse=e('div','learning-browse');browse.append(button('按领域与标签浏览','text-button',()=>{state.learningHome=false;state.global=true;state.graphTag=null;state.knowledgeMode='domains';history.pushState(null,'','#wiki-overview');render({resetScroll:true});}),button('查看来源材料','text-button',()=>{state.learningHome=false;state.global=true;state.graphTag=null;state.knowledgeMode='materials';history.pushState(null,'','#wiki-overview&mode=materials');render({resetScroll:true});}));body.append(browse);host.append(body);
 if(store.knowledge.scope?.truncated)body.append(e('p','candidate-note','只显示当前返回的知识；列表不代表全部知识库。'));
}
function renderWiki(){
 if(state.global&&state.graphTag&&wikiItems.find(p=>p.id===state.wiki)?.isMaterial){const item=wikiItems.find(p=>p.id===state.wiki);state.global=false;state.graphTag=null;state.wikiOrigin=KnowledgeNavigation.defaultOrigin(item);state.knowledgeMode='materials';history.replaceState(null,'',KnowledgeNavigation.readerHash(item,state.wikiOrigin));}
 if(store.errors.knowledge)issue($('main'),store.errors.knowledge,()=>refresh());if(!store.knowledge){if(!store.errors.knowledge)issue($('main'),null);return;}
 if(state.learningHome&&state.global&&!state.graphTag){renderLearningHome($('main'));return;}
 const workspace=e('section','knowledge-workspace'),content=e('div','knowledge-workspace-content');workspace.append(renderKnowledgeWorkspaceBar(),content);$('main').append(workspace);
 if(!state.global){renderWikiReader(content);return;}
 const host=e('div',state.graphTag?'tag-graph-host':'tag-hub-scroll');content.append(host);
 if(state.graphTag)renderTagGraph(host,state.graphTag);else renderTagOverview(host);
 if(store.knowledge.scope?.truncated){const note=e('p','knowledge-limit','当前显示 '+wikiItems.length+' / '+store.knowledge.scope.points_total+' 篇知识，已达到单次图谱上限。');host.prepend(note);}
}
function agents(){return VM.members(store.profiles?.profiles||[],store.status?.agents||[]);}
function renderAgents(){
 const split=e('div','split'+(state.detail?' detail-open':'')),pane=e('aside','list-pane agent-list'),list=e('div','list-scroll'),scroll=e('section','content-scroll'),rows=agents();
 pane.append(append(e('div','list-toolbar'),append(e('div','list-heading'),e('strong',null,'协作成员'),e('span','count',String(rows.length)))),list,e('div','list-footer','成员档案记录职责；通信记录保留参与过程。'));split.append(pane,scroll);$('main').append(split);
 if(!rows.length)split.classList.add('detail-open');if(!state.agent)state.agent=rows[0]?.id||'';
 rows.forEach(row=>{const b=button('','collab-row'+(row.id===state.agent?' selected':''),()=>{state.agent=row.id;state.detail=true;render();});b.append(avatar(row.id),append(e('span'),e('strong',null,row.title),e('p',null,VM.short(row.role||'职责尚未说明',90))));list.append(b);});
 for(const key of ['profiles','status'])if(store.errors[key])issue(list,store.errors[key],()=>refresh());
 const row=rows.find(r=>r.id===state.agent),content=e('div','agent-content');content.append(button('← 返回成员列表','mobile-back',()=>{state.detail=false;render();}),e('p','meta-line','讨论 / 成员'));
 if(row){
  content.append(append(e('div','agent-summary'),avatar(row.id),e('h2',null,row.title)),e('h3',null,'负责什么'),e('p',null,row.profile?.role||row.profile?.summary||row.role||'尚未记录职责，可先查看相关通信。'));
  const facts=e('div','member-activity');facts.append(e('span',null,'最近记录 '+date(row.runtime?.last_observed_at)),e('span',null,(row.runtime?.session_count||0)+' 次会话记录'));content.append(e('h3',null,'参与记录'),facts,
   button('查看相关通信 →','button',()=>{state.selected='';state.threadPinned=false;state.messageScope='all';history.pushState(null,'','#messages&q='+encodeURIComponent(row.id));restoreRoute();render({resetScroll:true});}),e('p','side-copy','查询此成员的发件、收件与提及记录。历史记录不代表当前在线。'));
  const details=e('details','member-technical');details.append(e('summary',null,'接入与来源'));const table=e('table','property-table');table.setAttribute('aria-label','成员接入与来源');
  [['成员标识',row.id],['职责档案',row.profile?.path||'未记录'],['适用范围',row.profile?.scope||'未记录'],['记录来源',(row.runtime?.machine_ids||[]).join('、')||'尚无宿主记录'],['通信核对',row.runtime?.verification_status==='verified'?'已见往返依据':row.runtime?'有通信记录，尚未核对往返':'尚无可见通信'],['身份说明','职责声明不代表身份认证或执行授权']].forEach(([k,v])=>table.append(append(e('tr'),e('td',null,k),e('td',null,v))));details.append(table);content.append(details);
 }else{content.append(e('h2',null,'谁来接着做？'),e('p',null,'接入 Agent 并开展工作后，这里会显示职责与通信记录。不会把“已登记”当成“正在执行”。'));}
 const teams=(store.profiles?.profiles||[]).filter(p=>p.kind==='team'||p.profile_kind==='team');if(teams.length){const details=e('details','member-technical');details.append(e('summary',null,'团队背景'));teams.forEach(team=>details.append(e('h3',null,team.title),e('p','side-copy',team.role||team.summary),e('div','drawer-path',team.path)));content.append(details);}
 const setup=e('details','member-technical');setup.append(e('summary',null,'接入新的成员'),e('p',null,'将接入说明交给相应 Agent，由它在当前知识库中工作。'),button('复制接入说明','button',async()=>{try{if(!store.guide)store.guide=await getJSON('/api/connection-guide');const guide=store.guide.guide||store.guide.instructions;if(!guide)throw new Error('接入说明暂时无法读取');try{await navigator.clipboard.writeText(typeof guide==='string'?guide:JSON.stringify(guide,null,2));toast('接入说明已复制');}catch{openDrawer('接入说明','手动复制接入说明',[e('pre',null,typeof guide==='string'?guide:JSON.stringify(guide,null,2))]);}}catch(error){toast(error.message);}}));content.append(setup);scroll.append(content);
}
function showAbout(){openDrawer('OKS','使用说明',[e('h3',null,'讨论：沟通与交接'),e('p',null,'查看交接、回复和结果。接收记录表示消息送达或读过，工作结果需要另行核对。'),e('h3',null,'目标：要做什么，做到哪里'),e('p',null,'把目标、进度、下一步和产物放在一起。需要换会话时，复制交接内容给接手者。'),e('h3',null,'学习：保留可复用经验'),e('p',null,'阅读知识和技能。任务中的改进建议先审核，再按明确范围用于后续工作；分享为公共知识是另一项决定。'),e('div','drawer-path',store.capabilities?.knowledge_base||'知识库路径读取中')]);}
function render({resetScroll=false}={}){const main=$('main');const keepScroll=!resetScroll&&main.dataset.page===state.page;const scrolls=keepScroll?[...main.querySelectorAll('.content-scroll,.list-scroll,.wiki-reading')].map(el=>[el.className,el.scrollTop]):[];const controls=[...main.querySelectorAll('input,textarea,select')].map((el,index)=>({key:el.id||el.name||`@${index}`,value:el.type==='checkbox'||el.type==='radio'?el.checked:el.value,start:el.selectionStart,end:el.selectionEnd}));const openDetails=[...main.querySelectorAll('details')].map((el,index)=>({key:el.id||`@${index}`,open:el.open}));const focused=document.activeElement,focusKey=focused?.id||focused?.name||null;const searching=focused?.matches('.list-toolbar .search input');const selection=searching?[focused.selectionStart,focused.selectionEnd]:null;main.dataset.page=state.page;destroyTagGraph();$('main').replaceChildren();$('pageTitle').textContent=titles[state.page];$('pagePurpose').textContent=({collaboration:'说清背景、判断与交接。',messages:'回看消息和回复，追溯交接。',wiki:'知识与方法，供下次工作使用。',agents:'谁负责什么，留下哪些参与记录。'})[state.page];document.title='OKS · '+titles[state.page];document.querySelectorAll('[data-page]').forEach(b=>{const on=b.dataset.page===state.page;b.classList.toggle('active',on);if(on)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');});if(state.page==='collaboration')renderCollaboration();else if(state.page==='messages')renderMessages();else if(state.page==='wiki')renderWiki();else renderAgents();for(const [cls,top]of scrolls){const target=[...main.querySelectorAll('.content-scroll,.list-scroll,.wiki-reading')].find(el=>el.className===cls);if(target)target.scrollTop=top;}const newControls=[...main.querySelectorAll('input,textarea,select')];for(const saved of controls){const el=saved.key.startsWith('@')?newControls[Number(saved.key.slice(1))]:main.querySelector('#'+CSS.escape(saved.key))||main.querySelector(`[name="${CSS.escape(saved.key)}"]`);if(el){if(el.type==='checkbox'||el.type==='radio')el.checked=saved.value;else el.value=saved.value;}}const newDetails=[...main.querySelectorAll('details')];for(const saved of openDetails){const el=saved.key.startsWith('@')?newDetails[Number(saved.key.slice(1))]:main.querySelector('#'+CSS.escape(saved.key));if(el)el.open=saved.open;}if(focusKey){const target=main.querySelector('#'+CSS.escape(focusKey))||main.querySelector(`[name="${CSS.escape(focusKey)}"]`);if(target){target.focus({preventScroll:true});if(typeof target.setSelectionRange==='function'&&selection)target.setSelectionRange(...selection);}}else if(searching){const input=$('main').querySelector('.list-toolbar .search input');if(input){input.focus({preventScroll:true});input.setSelectionRange(...selection);}}}
async function refresh(){if(refreshing)return;refreshing=true;$('refresh').disabled=true;$('refresh').textContent='读取中…';const endpoints={capabilities:'/api/mail/capabilities',profiles:'/api/mail/members',status:'/api/mail/status',knowledge:'/api/mail/knowledge-map?refresh=1',snapshot:'/api/mail/snapshot'};
 await Promise.allSettled([...Object.entries(endpoints),['daily','/api/daily/overview']].map(async([key,path])=>{try{store[key]=await getJSON(path);delete store.errors[key];if(key==='knowledge'){const data=VM.knowledge(store.knowledge);wikiItems=data.items;wikiLinks=data.links;wikiTagLinks=data.tagLinks;}}catch(error){store.errors[key]=error;}}));
 if(store.capabilities){$('kbName').textContent=store.capabilities.knowledge_base_name||'知识库';$('kbName').title=store.capabilities.knowledge_base;$('readMode').textContent='只读观察面 · 发信说明';$('readMode').title='点击查看 CLI / Agent 发信与回复命令';}
 store.threadErrors.clear();store.listErrors.clear();render();if(['collaboration','messages'].includes(state.page))await Promise.allSettled([loadList(listKey()),state.selected?loadThread(state.selected):Promise.resolve()]);else if(state.page==='wiki'&&!state.global&&state.wiki)await loadDocument(state.wiki);refreshing=false;$('refresh').disabled=false;$('refresh').textContent='刷新';$('statusText').textContent=Object.keys(store.errors).length||store.listErrors.size||store.threadErrors.size?'部分数据读取失败，可重试；已读内容仍保留。':'收到、读过与完成分开记录。';}
function restoreRoute(){
 state.learningHome=false;const route=location.hash.slice(1);const parts=new URLSearchParams(route);const legacy=parts.get('view');const name=route.split('&')[0];state.query='';state.detail=false;state.message='';
 if(legacy){state.page=({overview:'collaboration',inbox:'messages',timeline:'collaboration',knowledge:'wiki',members:'agents',agents:'agents'})[legacy]||'collaboration';if(state.page==='messages')state.messageScope='all';if(state.page==='wiki'){state.global=true;state.graphTag=null;state.knowledgeMode='domains';state.wikiOrigin=null;}}
 else if(name.startsWith('wiki-domain=')||name.startsWith('wiki-skill=')){const isDomain=name.startsWith('wiki-domain=');state.page='wiki';state.global=true;state.knowledgeMode=isDomain?'domains':'skills';try{state.graphTag=(isDomain?'domain:':'skills:')+decodeURIComponent(name.slice(isDomain?12:11));}catch{state.graphTag=(isDomain?'domain:':'skills:')+name.slice(isDomain?12:11);}restoreKnowledgeNavigation(parts);return;}
 else if(name.startsWith('wiki-tag=')){state.page='wiki';state.global=true;try{state.graphTag=decodeURIComponent(name.slice(9));}catch{state.graphTag=name.slice(9);}restoreKnowledgeNavigation(parts);return;}
 else if(['wiki','wiki-overview','wiki-reader'].includes(name)){state.learningHome=name==='wiki';state.page='wiki';state.global=name!=='wiki-reader';state.knowledgeMode=knowledgeModeNames[parts.get('mode')]?parts.get('mode'):'domains';state.graphTag=null;state.wiki=parts.get('path')||state.wiki;}
 else state.page=titles[name]?name:'collaboration';state.dailyEntry=parts.get('entry')||'';
 state.threadPinned=!!parts.get('thread');if(parts.get('thread')||!parts.get('entry')){state.dailyEntry='';store.dailyEntry=null;}state.selectedListKey=null;if(state.page==='messages'){state.messageScope=parts.get('scope')==='collaboration'?'current':'all';state.query=(parts.get('q')||'').slice(0,500);}if(parts.get('thread')){state.selected=parts.get('thread');state.detail=true;}if(parts.get('message'))state.message=parts.get('message');if(state.page==='wiki')restoreKnowledgeNavigation(parts);
}
document.querySelectorAll('[data-page]').forEach(b=>b.addEventListener('click',()=>{if(b.dataset.page==='wiki'){state.learningHome=true;state.knowledgeMode='domains';state.global=true;state.graphTag=null;state.wikiOrigin=null;state.fieldFilters={};state.graphContext=false;}navigate(b.dataset.page);}));
document.querySelectorAll('[data-route]').forEach(link=>link.addEventListener('click',()=>{window.location.assign(link.dataset.route);}));
$('refresh').onclick=()=>refresh();$('about').onclick=showAbout;if($('readMode'))$('readMode').onclick=showMailGuide;$('closeInspector').onclick=()=>$('inspector').close();$('inspector').addEventListener('close',()=>{drawerRevision++;});$('inspector').addEventListener('click',ev=>{if(ev.target===$('inspector')&&ev.clientX<$('inspector').getBoundingClientRect().left)$('inspector').close();});
document.addEventListener('oks:reconnected',event=>{if(event.detail?.changedRoot){state.selected=null;state.detail=false;state.threadPinned=false;state.selectedListKey=null;state.query='';history.replaceState(null,'','#collaboration');}void refresh();});
window.addEventListener('hashchange',()=>{restoreRoute();render();});window.addEventListener('popstate',()=>{restoreRoute();render();});
setInterval(async()=>{try{const next=await getJSON('/api/daily/overview');store.daily=next;if(state.page==='collaboration'&&!state.dailyEntry)render();}catch(error){store.errors.daily=error;}},7000);
restoreRoute();render();void refresh();
// Poll the snapshot without replacing the user's reading position or graph camera.
setInterval(async()=>{if(document.hidden||refreshing)return;try{const next=await getJSON('/api/mail/snapshot');if(store.snapshot&&JSON.stringify(next)!==JSON.stringify(store.snapshot)){ $('statusText').textContent='发现新记录，正在更新…'; await refresh(); }}catch{$('statusText').textContent='后台检查未成功，当前阅读内容保留；将自动重试。';}},20000);
