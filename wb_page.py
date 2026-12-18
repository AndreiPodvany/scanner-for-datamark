# -*- coding: utf-8 -*-
"""
wb_page.py — страница сканера для браузера.

Здесь лежит только разметка: HTML, стили и скрипт страницы. Ни данных, ни решений —
сервер (serve_web в wb_scanner.py) подставляет состояние в единственное место
«%STATE%» и отдаёт готовый текст браузеру. Поэтому страницу можно править, не
задевая логику учёта, а логику — не задевая разметку.

Ловушка, из-за которой страница раньше «белела» (лист 57): скрипт внутри PAGE
должен оставаться одним куском — если где-то в нём потерять перевод строки или
закрыть <script> раньше времени, браузер молча перестаёт работать. Самопроверка
(wb_scanner.py --selftest) проверяет, что все блоки <script> в PAGE целые.
"""


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<script>
window.__ready=0;
function __bad(t){try{
  var d=document.getElementById('jsfail');
  if(!d){d=document.createElement('div');d.id='jsfail';
    d.style.cssText='position:sticky;top:0;z-index:99;background:#a3424f;color:#fff;padding:10px 14px;font:14px system-ui;white-space:pre-wrap';
    document.body.insertBefore(d,document.body.firstChild);}
  d.textContent=t;
  try{clearTimeout(window.__wt);}catch(e){}
}catch(e){}}
window.onerror=function(m,src,l){__bad('ошибка страницы: '+m+' (строка '+l+'). Сканирование сейчас не работает — перезапустите ЗАПУСК.bat; если не помогло — покажите это сообщение.');};
window.__wt=setTimeout(function(){ if(!window.__ready) __bad('страница не запустилась: скрипт не выполнился, скан не пройдёт. Перезапустите ЗАПУСК.bat.'); },2500);
</script>
<title>Сканер WB + ЧЗ</title>
<style>
 body{font:15px/1.45 system-ui,Segoe UI,Arial;margin:0;background:#12151b;color:#e8eaf0}
 .w{max-width:1000px;margin:0 auto;padding:18px}
 input#c{width:100%;font:22px monospace;padding:14px;border-radius:10px;border:2px solid #4a5;
        background:#0b0e13;color:#dfe;outline:none}
 input#c.err{border-color:#c55}
 .card{background:#1a1f29;border:1px solid #2a3140;border-radius:12px;padding:14px;margin:12px 0}
 .k{color:#8b96ab;font-size:12px;text-transform:uppercase;letter-spacing:.06em}
 .v{font:16px monospace;word-break:break-all;min-height:22px}
 .ok{color:#7fe08a}.bad{color:#ff8b8b}.dim{color:#8b96ab}.edit{color:#ffd479}
 table{width:100%;border-collapse:collapse;font:13px monospace}
 td,th{border-bottom:1px solid #2a3140;padding:5px 6px;text-align:left;vertical-align:top}
 th{color:#8b96ab;font-weight:500}
 .hint{color:#8b96ab;font-size:13px}
 button{background:#26303f;color:#dfe;border:1px solid #3a4558;border-radius:8px;padding:6px 12px;
        font:14px system-ui;cursor:pointer;margin-right:6px}
 .tag{display:inline-block;min-width:20px;text-align:center;border-radius:5px;padding:0 5px;
      font:12px system-ui;background:#26303f;color:#9fb}
 .tag.D{background:#20413a}.tag.W{background:#2a3550}.tag.G{background:#3b3520}.tag.F{background:#4a2530}
 .bar{height:16px;border-radius:9px;background:#0b0e13;border:1px solid #2a3140;
      overflow:hidden;margin:9px 0 7px}
 .fill{height:100%;width:0;transition:width .3s linear;background:#4f9f6a}
 .bar.run .fill{background-image:linear-gradient(90deg,#2f6f4f 0 14px,#63c084 14px 28px);
                background-size:28px 100%;animation:mv .7s linear infinite}
 .bar.fail .fill{background:#a3424f}
 @keyframes mv{from{background-position:0 0}to{background-position:28px 0}}
</style>
<div class=w>
 <h2 style="margin:6px 0 12px">Сканер WB + Честный ЗНАК</h2>
 <div class=card id=loadcard style="display:none">
   <div class=k id=loadk>Загрузка сборочных заданий</div>
   <div class=bar id=loadbar><div class=fill id=loadfill></div></div>
   <div class=v id=loadstage style="font-size:14px">—</div>
   <div class=dim id=loadmsg></div>
 </div>
 <p class=hint>Кликни в поле и сканируй (сканер работает как клавиатура). Поле не нужно
  очищать — очистится само. Раскладка клавиатуры не важна: кириллица от русской раскладки
  переводится в латиницу автоматически.</p>
 <input id=c autofocus autocomplete=off placeholder="скануй сюда...">
 <div id=tokerr style="display:none;margin:10px 0;font:14px system-ui"></div>
 <div class=card>
   <div class=k>Код WB</div><div class=v id=wb>—</div>
   <div class=k style="margin-top:10px">Штрихкод товара (GTIN)</div><div class=v id=gt>—</div>
   <div class=k style="margin-top:10px">DataMatrix</div><div class=v id=dm>—</div>
   <div class=k style="margin-top:10px">GTIN / серийник из DataMatrix</div><div class=v id=gs>—</div>
   <div class=k style="margin-top:10px">Пар в файле</div><div class=v id=cnt>0</div>
   <div class=k style="margin-top:10px">Режим</div><div class=v id=modev>обычный</div>
   <div class=k style="margin-top:10px">Статус</div><div class=v id=msg>—</div>
   <div class=k style="margin-top:10px">Файл для отправки в ДатаМатрикс</div><div class=v id=sf>—</div>
 </div>
 <div class=card>
   <button onclick="wbSync()">Загрузить из ВБ</button>
   <button onclick="wbPush()">Восстановить коды + отправить на ВБ</button>
   <button onclick="clearAll()">Очистить список пар</button>
   <button id=btnoff onclick="editOff()" disabled>Отменить правку</button>
 </div>
 <div class=card id=lostcard style="display:none">
   <div class=k>Заменённая пара</div>
   <div class=v id=lostv style="font-size:14px">—</div>
 </div>
 <div class=card id=rcard style="display:none">
   <div class=k>Восстановленные коды: изначальный — восстановленный</div>
   <div class=v id=rlist style="font-size:13px;white-space:pre-wrap;word-break:break-all">—</div>
 </div>
 <div class=card id=fillcard style="display:none">
   <div class=k>Добор кодов по списку сборки</div>
   <div class=v id=fillv style="font-size:14px">—</div>
 </div>
 <div class=card id=audcard style="display:none">
   <div class=k id=audk>Сверка сборки</div>
   <div id=aud></div>
 </div>
 <div class=card><div class=k>Последние сканы</div><div id=sc class=dim>—</div></div>
 <div class=card><div class=k>Последние 30 пар</div><div id=tbl></div></div>
</div>
<script>
const $=id=>document.getElementById(id);
const c=$('c');
let tmr=null, lastv='', lastt=0;
// Лист 49: звук — готовый файл, а не синтез. Сервер отдаёт /snd/ok и /snd/bad из папки
// «звуки», страница просто проигрывает нужный: одинаково во всех браузерах.
// Какой звук положен — по-прежнему решает сервер (поле snd): страница не гадает.
const aud={};
// Лист P: по звуку на действие. Список закрытый — ключ из ответа сервера (поле snd)
// берётся только отсюда, чужой адрес страница не грузит. Файлы те же, из папки «звуки».
const SND_KEYS=%SNDKEYS%;
SND_KEYS.forEach(function(k){try{const a=new Audio('/snd/'+k);a.preload='auto';aud[k]=a;}catch(e){}});
function snd(k){
  const a=aud[k]; if(!a) return;
  try{ a.currentTime=0; const p=a.play(); if(p&&p.catch) p.catch(()=>{}); }catch(e){}
}
// Браузер пускает звук только после действия человека: первый клик или клавиша один раз
// «прогревают» оба файла, дальше они играют по команде сервера.
let primed=false;
function prime(){
  if(primed) return; primed=true;
  Object.keys(aud).forEach(k=>{
    const a=aud[k]; if(!a) return;
    try{
      a.muted=true;
      const p=a.play();
      if(p&&p.then) p.then(()=>{a.pause();a.currentTime=0;a.muted=false;}).catch(()=>{a.muted=false;});
    }catch(e){ a.muted=false; }
  });
}
document.addEventListener('keydown',prime,{passive:true});
document.addEventListener('pointerdown',prime,{passive:true});
function fire(){ if(!c.value) return;
  const v=c.value; c.value='';
  if(v===lastv && Date.now()-lastt<800) return;   // двойная отправка одного скана
  lastv=v; lastt=Date.now(); send(v);
}
c.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();clearTimeout(tmr);fire();}};
// сканер без суффикса Enter: считаем скан законченным по паузе
c.oninput=()=>{clearTimeout(tmr);tmr=setTimeout(fire,300);};   // 0.3 с тишины после последнего символа — только тогда ввод считается полным
async function send(v){
  try{
    const r=await fetch('/api/scan',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({code:v})});
    if(!r.ok){ __bad('программа ответила '+r.status+' — скан не принят. Перезапустите ЗАПУСК.bat.'); return; }
    const s=await r.json();
    paint(s);
    snd(s.snd);
    c.focus();
  }catch(e){
    __bad('нет связи с программой ('+((e&&e.message)||e)+'). Окно с программой закрыто? Запустите ЗАПУСК.bat заново.');
  }
}
let busy=false, pollT=null, pollBusy=false;
function lockBtns(on){
  document.querySelectorAll('button').forEach(b=>{if(b.dataset.nolock)return;b.disabled=!on;});
}
async function post(u){
  if(busy)return;                       // второй клик по кнопке ничего не ломает
  busy=true;lockBtns(false);
  try{const r=await fetch(u,{method:'POST'});paint(await r.json());}
  catch(e){}
  finally{busy=false;lockBtns(true);c.focus();poll();}
}
async function poll(){
  if(pollBusy)return;
  pollBusy=true;
  try{
    const r=await fetch('/api/state',{cache:'no-store'});
    const s=await r.json();
    paint(s);
    if(s&&s.prog&&s.prog.active){clearTimeout(pollT);pollT=setTimeout(poll,700);}
  }catch(e){}
  pollBusy=false;
}
function paintLoad(p){
  const card=$('loadcard');
  if(!p||(!p.active&&!p.ended)){card.style.display='none';return;}
  card.style.display='';
  const ok=p.ok!==false;
  const pct=p.active?Math.max(7,Math.min(99,p.pct||0)):(ok?100:Math.max(7,Math.min(99,p.pct||0)));
  $('loadfill').style.width=pct+'%';
  $('loadbar').className='bar'+(p.active?' run':(ok?'':' fail'));
  $('loadk').textContent=p.active?'Загрузка сборочных заданий: запрос отправлен, ждём WB'
      :(ok?'Загрузка сборочных заданий: готово':'Загрузка сборочных заданий: не получилось');
  $('loadstage').textContent=(p.stage||'—')+(p.elapsed?'   ·   '+p.elapsed+' с':'');
  $('loadmsg').textContent=p.msg||'';
}
// На складе нужны ровно два действия: забрать заказы и отдать коды.
const clearAll=()=>{ if(confirm('Очистить список пар? Строки уйдут в архив data/сессии, «КОДЫ-ДАТАМАТРИКС.txt» обнулится, сканировать начнёте с чистого листа.')) post('/api/clear_all'); };   // третья кнопка: список не растёт вечно
const editOff=()=>post('/api/edit_off');   // Лист 51: выйти из правки, ничего не записав
const wbSync=()=>post('/api/wb_sync');   // загрузить заказы из ВБ
const wbPush=()=>{ if(confirm('Восстановить коды и отправить на ВБ? Сначала восстановление битых кодов, затем запись на стороне Wildberries.')) post('/api/wb_push'); };
function esc(s){return String(s==null?'':s).replace(/[&<>]/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[m]));}
function paint(s){
  if(!s)return;
  const te=$('tokerr');
  if(s.tokerr){te.style.display='';te.className='bad';te.textContent='ТОКЕН WB НЕ ГОДИТСЯ: '+s.tokerr;}
  else{te.style.display='none';te.textContent='';}
  $('wb').textContent=s.wt||'—';$('dm').textContent=(s.dm_show||s.dm||'—')+(s.gsn?'   ·   GS×'+s.gsn:'');
  $('gt').textContent=s.gtin||'—';
  $('gs').textContent=s.gtin_dm?(s.gtin_dm+' / '+s.sn):'—';
  $('cnt').textContent=s.rows;
  // режим правки: в консоли он виден, значит и здесь должен быть виден
  const md=$('modev');
  if(s.edit_id){md.textContent='правится #'+s.edit_id+(s.editing?', режим правки':'');md.className='v edit';}
  else if(s.mode==='find'){md.textContent='поиск — отсканируйте код';md.className='v edit';}
  else{md.textContent='обычный';md.className='v dim';}
  // Лист 51: кнопка «Отменить правку» живая только когда правка есть — иначе она
  // просто не нажимается и не задаёт вопросов.
  const bo=$('btnoff'); if(bo) bo.disabled=!(s.edit_id||s.editing);
  $('sf').textContent=(s.sessfile||'—')+(s.sesscount!==undefined?'   ·   кодов: '+s.sesscount:'');
  const lc=$('lostcard');
  if(s.lost){
    lc.style.display='';
    $('lostv').innerHTML='<span class=bad>заменено и не сохранено</span> в '+esc(s.lost.at||'')
      +'<br>'+esc(s.lost.wb||'—')+' · '+esc((s.lost.dm||'—').slice(0,40))
      +'<div class=dim>если этот код ещё нужен — отсканируйте его заново</div>';
  }else{
    lc.style.display='none';
  }
  const rc=$('rcard'), rl=(s.restored||[]);
  if(rl.length){
    rc.style.display='';
    // x[2] — пометка «048 не совпал»: такой код подобран без сверки товара
    $('rlist').textContent=rl.map(x=>x[0]+' — '+x[1]+(x[2]?'   ('+x[2]+')':'')).join('\\n');
  }else{
    rc.style.display='none';
  }
  const m=$('msg');m.textContent=s.last||'—';m.className='v '+(s.ok?'ok':'bad');
  c.className=s.ok?'':'err';
  if(s.scans!==undefined){
    let h='';
    (s.scans||[]).slice().reverse().forEach(i=>{
      h+=`<div style="margin:3px 0"><span class=dim>${i.at}</span> <span class="tag ${i.kind}">${i.kind}</span> `
        +`<span class=dim>${esc(i.kname)}</span> <span class=v style="display:inline;word-break:break-all">`
        +`${esc(i.value)}</span>${i.note?' <span class=dim>('+esc(i.note)+')</span>':''}</div>`;
    });
    $('sc').innerHTML=h||'—';
  }
  if(s.table!==undefined){
    let h='<table><tr><th>#</th><th>WB</th><th>штрихкод</th><th>DataMatrix</th><th>обн.</th></tr>';
    (s.table||[]).forEach(r=>{h+=`<tr><td>${r.id}</td><td>${esc(r.wb)}</td><td>${esc(r.gtin)}</td>`+
      `<td style="word-break:break-all">${esc(r.dm)}</td><td>${esc(r.updated)}</td></tr>`;});
    $('tbl').innerHTML=h+'</table>';
  }
  paintAudit(s);
  paintLoad(s.prog);
}
function paintAudit(s){
  const fc=$('fillcard'), ac=$('audcard');
  if(s.fill && s.fill.left){
    fc.style.display='';
    const skus=(s.fill.next_skus||[]).join(', ');
    $('fillv').innerHTML='осталось <b>'+s.fill.left+'</b>, принято '+s.fill.done+'<br>'
      +'следующий: заказ <b>'+esc(String(s.fill.next))+'</b>'
      +(s.fill.next_barcode?' · стикер '+esc(s.fill.next_barcode):'')
      +(skus?'<br>товар: '+esc(skus):'')
      +(s.fill.next_article?' · артикул '+esc(s.fill.next_article):'')
      +'<div class=dim>сканируйте DataMatrix — программа сама подставит его в этот заказ</div>';
  }else if(s.fill){
    fc.style.display=''; $('fillv').textContent='очередь пуста — все заказы сборки с кодом';
  }else{
    fc.style.display='none';
  }
  if(!s.audit){ac.style.display='none';return;}
  ac.style.display='';
  const c=s.audit.counts||{};
  $('audk').textContent='Сверка сборки: '+s.audit.src;
  let h='<div class=dim style="margin-bottom:6px">в порядке '+((c.ok)||0)
    +' · нужен код '+((c.need)||0)+' · битых '+((c.bad)||0)
    +' · не отправлено '+((c.unsent)||0)+' · расходится '+((c.differs)||0)
    +' · без заказа '+((c.loose)||0)+'</div>';
  const items=s.audit.items||[];
  if(!items.length){
    h+='<div class=ok>у всех заказов сборки есть код и он на WB</div>';
  }else{
    h+='<table><tr><th>заказ WB</th><th>стикер</th><th>товар</th><th>проверка</th><th>что делать</th></tr>';
    items.forEach(i=>{
      const good=(i.skus||[]).join(', ');
      const t=(i.article?esc(i.article):'')
        +(i.article&&good?' · ':'')+(good?esc(good):'');
      h+='<tr><td>'+esc(String(i.oid))+'</td><td>'+esc(i.barcode||'—')+'</td>'
        +'<td>'+((t)?t:'<span class=dim>—</span>')+'</td>'
        +'<td class="'+(i.verdict==='ok'?'ok':'bad')+'">'+esc(i.label)+'</td>'
        +'<td>'+esc(i.why)+'</td></tr>';
    });
    h+='</table>';
    if((s.audit.need||[]).length)
      h+='<div class=dim style="margin-top:8px">Нажмите «Добрать коды» — программа проведёт по этим заказам по порядку.</div>';
  }
  $('aud').innerHTML=h;
}
paint(%STATE%);
poll();
window.__ready=1;
window.addEventListener('focus',function(){try{c.focus();}catch(e){}});
</script></html>"""
