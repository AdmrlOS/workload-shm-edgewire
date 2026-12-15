'use strict';
const $ = id => document.getElementById(id);
const show = (id, value) => { if ($(id).textContent !== String(value)) $(id).textContent = value; };
const roles = ['camera','detector','motion','console'];
const fmt = (v, digits=1) => Number.isFinite(v) ? v.toFixed(digits) : '—';
const num = v => Number.isFinite(v) ? v.toLocaleString('en-US') : '—';
const hex = v => v.toString(16).toUpperCase().padStart(8,'0');
const sleep = ms => new Promise(resolve => setTimeout(resolve,ms));
const ctx = $('frame').getContext('2d');
const scene = {pickup_area:{inner_radius:.625,outer_radius:.70,min_yaw:-1.1,max_yaw:1.1},drop_zone:[.55,.38,0]};
let view, state, sample, jog, lastMessage=0, online=false;
try { view=new ArmView($('arm')); }
catch { $('fallback').hidden=false; }
$('orbit').onclick=()=>{ if(view){view.yaw=-1.34;view.pitch=.60;view.distance=2.04;view.draw();} };
function controlState() {
  const m=state?.motion;
  const locked=!online || !m?.positions || m.stopped;
  for(const id of ['manual','new','home','reset']) $(id).disabled=locked || m?.busy;
  $('pause').disabled=!online || state?.paused;
  $('stop').disabled=!online;
  $('pick').disabled=locked || (!m?.busy && (!state?.healthy || !state?.detector?.xy || m?.ball?.held || m?.ball?.placed));
  $('pick').querySelector('span').textContent=m?.busy?'Hold':m?.ball?.placed?'Placed':'Run pick';
  $('stop').querySelector('span').textContent=m?.stopped?'Resume':'Stop';
  $('stop').classList.toggle('active',!!m?.stopped);
  if(locked || m?.busy) manual(false);
}
function status(id, good, label) {
  $(id).classList.toggle('ok',good);
  show(id,label);
}
function render(s) {
  state=s;online=true;
  const {camera:c,detector:d,motion:m,console:{identity:i},healthy,paused,shared,distinct}=s;
  const local=!i.object;
  status('link',true,'Connected');
  show('arch',i.arch.toUpperCase() + (local?' / LOCAL':' / LINUX'));
  status('verified',healthy,paused?'Detector paused':!healthy?'Waiting for frames':
    local?'Local processes':shared && distinct?'4 services · 1 IPC namespace':'Check isolation');
  show('fps',fmt(c.fps));
  show('bw',fmt(c.bytes_per_s/1e6)+' MB/s · #'+num(c.seq));
  show('delay',paused?'—':fmt(d.p95_ms,2));
  show('hz',fmt(m.hz,0));
  show('locked',m.source_seq?'Target frame #'+num(m.source_seq):'Tracking #'+num(m.seen_seq));
  show('verifiedCount',num(d.verified));
  show('errors',num(d.errors)+' CRC errors · '+num(d.skipped)+' skipped');
  show('path',i.path);
  show('size',s.slots+' slots  /  '+fmt(i.size/1048576,2)+' MiB'+(i.capacity?' of '+fmt(i.capacity/1048576,0)+' MiB':''));
  $('frozen').hidden=healthy;
  show('frozen',paused?'Detector paused · last sample':'Waiting for verified frames');
  controlState();
  if(m.positions){
    show('phase',m.phase);
    if(performance.now() >= lastMessage)
      show('message',m.phase==='Ready'?'Move the orange ball to the blue pad.':m.message);
    view?.setState(m.positions,view.geometry,m.ball,scene);
    m.positions.forEach((v,j)=>show('q'+j,j===5?fmt(v*1000,0)+' mm':fmt(v*180/Math.PI,0)+'°'));
  }
  if(!$('details').hidden){
    show('proof',local?'Local POSIX processes. Linux namespace checks are available in the container deployment.':
      shared && distinct?'All four services see the same IPC namespace and shared memory object. Each has a separate mount namespace.':'The services have not yet proved both sharing and isolation.');
    show('stats','The detector checked '+num(d.verified)+' frames with '+num(d.errors)+' CRC errors. It skipped '+num(d.skipped)+' frames while following the newest slot. The median publish-to-detection time is '+fmt(d.p50_ms,2)+' ms across the last '+num(d.samples)+' frames.');
    for(const role of roles){
      const id=s[role].identity??{};
      const cells=$(role+'-row').children;
      [role,role==='camera'?'shareable':'service:camera',id.ipc,id.object,id.mnt].forEach((v,n)=>{cells[n].textContent=v??'—';});
    }
  }
}
async function drawSample(f) {
  if(!f.seq || f.seq===sample?.seq && f.at===sample?.at)return;
  const image=new Image();
  image.src='data:image/png;base64,'+f.preview;
  await image.decode();
  ctx.drawImage(image,0,0);
  if(f.pixel){
    const [x,y]=f.pixel;
    ctx.save();ctx.translate(x,y);
    ctx.strokeStyle='#ff8737';ctx.lineWidth=5;
    for(let k=0;k<4;k++){
      ctx.beginPath();ctx.moveTo(-38,-14);ctx.lineTo(-38,-38);ctx.lineTo(-14,-38);ctx.stroke();ctx.rotate(Math.PI/2);
    }
    ctx.restore();
  }
  sample=f;
  show('frameid','Frame #'+num(f.seq)+' / '+(f.match?'CRC OK':'CRC error'));
  show('coord',f.xy?'X '+fmt(f.xy[0]*1000,0)+'  Y '+fmt(f.xy[1]*1000,0)+' mm':'No marker');
  show('evidence','Frame #'+num(f.seq)+' occupies slot '+f.slot+'. The three CRC32 readings cover the same '+num(f.bytes)+' camera bytes.');
  ['expected','observed','console_crc'].forEach((k,n)=>show('c'+(n+1),hex(f[k])));
}
async function poll(endpoint, period, handler){
  for(;;){
    const start=performance.now();
    try{
      const res=await fetch('api/'+endpoint,{signal:AbortSignal.timeout(3000)});
      if(!res.ok)throw Error(res.status);
      await handler(await res.json());
    }catch(e){
      if(endpoint==='state'){
        online=false;controlState();status('link',false,'Disconnected');
        status('verified',false,'Last reading');show('phase','Offline');show('message','Reconnecting to the console…');
        $('frozen').hidden=false;show('frozen','Last sample');
      }
      await sleep(700);
    }
    await sleep(document.hidden?900:Math.max(10,period-performance.now()+start));
  }
}
const gpuNames={memfd:'memfd',dmaheap:'dma-heap',cuda_fd:'CUDA fd',cuda_ipc_legacy:'CUDA IPC (legacy)'};
const benchNames={cuda_zero_copy_pool:'CUDA fd, pooled',cuda_import_every_frame:'CUDA fd, import per frame',
  dmabuf_zero_copy_pool:'dma-buf, pooled',memfd_zero_copy_pool:'memfd, pooled',
  gpu_copy_via_shm:'GPU copy via /dev/shm',cpu_copy_via_shm:'CPU copy via /dev/shm'};
function cell(text){const td=document.createElement('td');td.textContent=text;return td;}
function renderGpu(g){
  $('gpu').hidden=false;
  status('gpustatus',g.done,g.done?'Complete':'Running');
  show('gpuname',g.env?.gpu?g.env.gpu+' · CUDA driver '+g.env.driver:g.env?'No CUDA on this host':'');
  $('gpuname').title=g.env?.cuda_why||'';
  const tests=$('gputests');tests.replaceChildren();
  for(const t of g.tests){
    const span=document.createElement('span');span.textContent=(gpuNames[t.test]||t.test)+' ';
    const b=document.createElement('b');b.textContent=t.ok?'OK':'No';b.title=t.why||'';span.append(b);tests.append(span);
  }
  const body=$('gpubench');body.replaceChildren();
  for(const r of g.benches){
    const tr=document.createElement('tr');
    tr.append(cell(benchNames[r.bench]||r.bench),cell(r.frame),
      cell(r.ok===false?'failed':fmt(r.handoff_p50_us,1)+' µs'),cell(r.ok===false?'':fmt(r.handoff_p99_us,1)+' µs'),
      cell(r.bytes_copied_per_frame===undefined?'':num(r.bytes_copied_per_frame)),
      cell(Number.isFinite(r.producer_cpu_us_per_frame)?fmt(r.producer_cpu_us_per_frame,1)+' µs':''));
    body.append(tr);
  }
}
async function send(action, options={}){
  try{
    const res=await fetch('api/control',{method:'POST',headers:{'Content-Type':'application/json','X-Cell':'1'},
      body:JSON.stringify({action,...options}),signal:AbortSignal.timeout(2500)});
    if(!res.ok)throw Error((await res.json()).error);
  }catch(e){lastMessage=performance.now()+2400;show('message',e.message);}
}
function endJog(){
  if(!jog)return;
  jog=null;
  send('hold');
}
function manual(open){
  if(!open)endJog();
  $('jog').hidden=!open;
  $('manual').setAttribute('aria-expanded',String(open));
}
$('manual').onclick=()=>manual($('jog').hidden);
$('close').onclick=()=>manual(false);
$('stop').onclick=()=>{jog=null;manual(false);send(state.motion.stopped?'resume':'stop');};
$('pick').onclick=()=>{manual(false);send(state.motion.busy?'hold':'pick');};
for(const action of ['new','home','reset','pause']) $(action).onclick=()=>{manual(false);send(action);};
for(const role of roles){
  const row=document.createElement('tr');row.id=role+'-row';
  for(let k=0;k<5;k++)row.append(document.createElement('td'));
  $('roles').append(row);
}
$('inspect').onclick=()=>{
  const open=$('details').hidden;
  $('details').hidden=!open;$('inspect').setAttribute('aria-expanded',String(open));
  $('inspect').querySelector('span').textContent=open?'↑':'↓';
  if(open)$('details').scrollIntoView({behavior:'smooth',block:'nearest'});
};
$('save').onclick=()=>{
  if(!sample)return;
  const url=URL.createObjectURL(new Blob([JSON.stringify({state,sample},null,2)],{type:'application/json'}));
  const a=document.createElement('a');a.href=url;a.download='vision-cell-'+sample.seq+'.json';a.click();
  setTimeout(()=>URL.revokeObjectURL(url),2000);
};
['Base','Shoulder','Elbow','Wrist pitch','Wrist roll','Gripper'].forEach((name,joint)=>{
  const row=document.createElement('div');row.textContent=name;
  const value=document.createElement('span');value.id='q'+joint;row.append(value);
  for(const direction of [-1,1]){
    const btn=document.createElement('button');btn.textContent=direction<0?'−':'+';
    btn.setAttribute('aria-label',name+(direction<0?' decrease':' increase'));
    async function start(){
      if(jog || !online)return;
      const task=jog={joint,direction};
      while(jog===task){await send('jog',task);await sleep(90);}
    }
    btn.onpointerdown=e=>{e.preventDefault();btn.setPointerCapture(e.pointerId);start();};
    btn.onlostpointercapture=endJog;
    btn.onkeydown=e=>{if([' ','Enter'].includes(e.key)){e.preventDefault();start();}};
    btn.onkeyup=endJog;
    row.append(btn);
  }
  $('joints').append(row);
});
window.addEventListener('blur',endJog);
document.addEventListener('visibilitychange',()=>{if(document.hidden)endJog();});
window.addEventListener('keydown',e=>{if(e.key==='Escape'){manual(false);if(online)send('hold');}});
controlState();
poll('state',65,render);
poll('sample',210,drawSample);
// GPU stage (compose.gpu.yaml only): fast while the probe runs, then rarely.
(async()=>{for(let wait=2000;;await sleep(document.hidden?15000:wait)){
  try{const res=await fetch('api/gpu',{signal:AbortSignal.timeout(3000)});
    if(res.ok){const g=await res.json();renderGpu(g);wait=g.done?15000:1500;}else wait=10000;}
  catch{wait=5000;}
}})();
