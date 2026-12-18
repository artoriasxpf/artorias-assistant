const $ = id => document.getElementById(id);
let token,cloud=false;
async function api(path, body) {
    if (!token) {
        const response = await fetch('/bootstrap', {cache:'no-store'});
        if (!response.ok) throw Error('无法连接本地服务');
        const settings=await response.json();
        cloud=settings.deployment==='cloud';
        token=cloud ? sessionStorage.getItem('artoriasCloudAccount') : settings.token;
        if(!token) throw Error('请返回会话并登录账户');
    }
    const response = await fetch('/api/'+path, {headers:{...(cloud?{'Authorization':'Bearer '+token}:{'x-artorias-token':token}),'Content-Type':'application/json'},
        ...(body === undefined ? {} : {method:'POST',body:JSON.stringify(body)})});
    if (response.status === 401) token = null;
    const data = await response.json();
    if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail));
    return data;
}
const showError = error => { $('error').textContent = error.message; };
function button(title, action) {
    const b = document.createElement('button'); b.textContent = title;
    b.onclick = async () => { b.disabled = true; try { $('error').textContent=''; await action(); await refresh(); }
        catch(e) { showError(e); } finally { b.disabled=false; } };
    return b;
}
async function refresh() {
    const rules=await api('automations');
    $('dispatchControls').hidden=cloud;
    if(!cloud){
    const runtime=await api('local/runtime').catch(()=>null);
    const health=runtime&&await api('local/health').catch(()=>null);
    $('dispatchControls').hidden=!runtime;
    if(runtime){
    $('status').textContent = !health?.healthy ? '服务异常或正在重启，请检查日志' : runtime.paused ? '已暂停新任务派发' : '正在运行，监听已启用规则';
    $('pause').disabled = !!runtime.paused; $('resume').disabled = !runtime.paused;
    }}
    $('rules').replaceChildren();
    for (const item of rules) {
        const rule=JSON.parse(item.rule);
        const row=document.createElement('article'), title=document.createElement('strong'), details=document.createElement('p'), history=document.createElement('div');
        title.textContent=rule.goal;
        details.textContent=[item.enabled?'已启用':'已停用', rule.kind, rule.event_type, rule.topic, item.next_fire?new Date(item.next_fire*1000).toLocaleString():null, item.last_error].filter(Boolean).join(' · ');
        row.append(title,details,
            button(item.enabled?'停用':'启用',()=>api('automations/'+item.id+'/enabled',{enabled:!item.enabled})),
            button('立即运行',()=>api('automations/'+item.id+'/fire',{request_key:crypto.randomUUID()})));
        for (const event of await api('automations/'+item.id+'/events')) {
            const p=document.createElement('p');p.textContent=new Date(event.observed_at*1000).toLocaleString()+' · '+event.status+' · 会话 '+event.session_id;
            history.append(p);
        }
        row.append(history); $('rules').append(row);
    }
}
$('kind').onchange=()=>{const kind=$('kind').value;$('event').hidden=kind!=='event';$('once').hidden=kind!=='once';$('weekly').hidden=!['daily','weekly'].includes(kind);$('weekday').parentElement.hidden=kind==='daily';$('file').hidden=kind!=='file';$('source').hidden=!['process_exit','run_finished'].includes(kind);};
$('rule').onsubmit=async e=>{
    e.preventDefault();
    const submit=e.submitter; submit.disabled=true;
    try {
        const kind=$('kind').value, rule={kind,session_id:$('session').value,goal:$('goal').value};
        if(kind==='event') Object.assign(rule,{event_type:$('eventType').value,topic:$('topic').value});
        if(kind==='once') rule.at=new Date($('at').value).toISOString();
        if(['daily','weekly'].includes(kind)){const [hour,minute]=$('time').value.split(':').map(Number);Object.assign(rule,{weekday:+$('weekday').value,hour,minute,timezone:$('tz').value});}
        if(['process_exit','run_finished'].includes(kind)) rule.source_id=$('sourceId').value;
        if(kind==='file') Object.assign(rule,{directory:$('dir').value,suffix:$('suffix').value,stable_seconds:+$('stable').value});
        await api('automations',rule);$('goal').value='';$('error').textContent='';await refresh();
    } catch(e){showError(e);} finally{submit.disabled=false;}
};
$('refresh').onclick=()=>refresh().catch(showError);
$('pause').onclick=()=>api('local/runtime/dispatch',{enabled:false}).then(refresh).catch(showError);
$('resume').onclick=()=>api('local/runtime/dispatch',{enabled:true}).then(refresh).catch(showError);
try{
    const caps=await api('event-intake/capabilities');
    const external=caps.events.filter(e=>e.ingress==='authenticated');
    if(external.length){
        $('kind').add(new Option('外部事件','event'));
        for(const e of external) $('eventType').add(new Option(e.event_type,e.event_type));
    }
    if(!caps.events.some(e=>e.event_type==='workspace.file.stable')) $('kind').querySelector('[value=file]')?.remove();
    for(const session of await api('sessions')){
        const option=document.createElement('option');option.value=session.id;option.textContent=session.title||session.id;$('session').append(option);
    }
    $('tz').value=Intl.DateTimeFormat().resolvedOptions().timeZone||'UTC';
    await refresh();
}catch(e){showError(e);}
