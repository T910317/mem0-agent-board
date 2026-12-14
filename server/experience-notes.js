// 經歷卡與共用記憶可以同號。每張卡用自己的資料物件保留草稿與展開狀態。
'use strict';
window.installExperienceNotes = function ({Q, esc, toast, hideToast, feetHtml, remember}) {
const cards = new WeakMap(), expanded = new WeakSet();
const base = {exp: '/board/api/experience/', mem: '/board/api/memory/'};
let footBusy = false;

function feetOf(item, fresh) {
    if (item.src === 'mem' || !Array.isArray(item.notes)) {
        return item.feet ? feetHtml(item.feet, fresh) : item.feetH || feetHtml([]);
    }
    const lines = item.notes.map((note, i) =>
        '<div class="foot' + (fresh && i === item.notes.length - 1 ? ' new' : '') + '">' +
        '<span class="fd">' + esc(note.date) + ' 使用者補充</span>' +
        '<span class="ft">' + esc(note.text) + '</span>' +
        '<button type="button" class="fremove" data-index="' + i + '">拿掉</button></div>');
    return '<div class="feet">' + lines.join('') + '</div>';
}

function cardFor(item) {
    if (!cards.has(item)) {
        const template = document.createElement('template');
        template.innerHTML = exCard(item);
        cards.set(item, template.content.firstElementChild);
    }
    return cards.get(item);
}

function lookup(kind, id) {
    return exItems.find(x => (x.src === 'mem' ? 'mem' : 'exp') === kind && x.id === id);
}

async function post(kind, path, data) {
    const r = await fetch(base[kind] + path, {
        method: 'POST', headers: {Accept: 'application/json', 'Content-Type': 'application/json'},
        body: JSON.stringify(data)
    });
    const result = await r.json().catch(() => ({error: '讀不到結果，請重新整理後核對'}));
    if (!r.ok || result.error) throw new Error(result.error || '暫時無法修改，請重新整理');
    return result;
}

function paint(kind, id, result, fresh = false) {
    const item = lookup(kind, id);
    if (item) {
        item.feet = result.feet;
        if (kind === 'exp') {
            item.notes = result.notes;
            item.revision = result.revision;
            item.version = result.version;
            if (typeof result.text === 'string') item.text = result.text;
        }
        const card = cards.get(item);
        const feet = card?.querySelector('.feet');
        if (feet) feet.outerHTML = feetOf(item, fresh);
        const body = card?.querySelector('.bd');
        if (body && kind === 'exp') body.textContent = item.text;
    }
    if (kind === 'mem') {
        remember(id, result.feet);
        for (const h of document.querySelectorAll('[data-fid="' + CSS.escape(id) + '"]:not(.ex)')) {
            const feet = h.querySelector('.feet');
            if (feet) feet.outerHTML = feetHtml(result.feet, fresh);
            if (h.matches('article.mem')) {
                h.dataset.base ??= h.dataset.text;
                h.dataset.text = h.dataset.base + ' ' + result.feet.join(' ').toLowerCase();
            }
        }
    }
    exStats();
    exRender();
}

function openFoot(btn) {
    if (!btn.closest('[data-fid]')) return;
    btn.hidden = true;
    const box = document.createElement('div');
    box.className = 'fbox';
    box.innerHTML = '<textarea maxlength="500" aria-label="補充內容" placeholder="補充後來的變化或現在的想法"></textarea>' +
        '<div class="frow"><span class="fcount">0／500</span><button type="button" class="fno">取消</button>' +
        '<button type="button" class="go">加上去</button></div><div class="ferr" role="alert" hidden></div>';
    btn.after(box);
    box.querySelector('textarea').focus();
}

function closeFoot(box) {
    const btn = box.previousElementSibling;
    box.remove();
    if (btn?.classList.contains('fadd')) {
        btn.hidden = false;
        btn.focus();
    }
}

async function sendFoot(box) {
    if (footBusy) return;
    const host = box.closest('[data-fid]'), id = host.dataset.fid, kind = host.dataset.fkind || 'mem';
    const text = box.querySelector('textarea').value.trim(), err = box.querySelector('.ferr');
    if (!text) {
        err.textContent = '先寫一點內容再加';
        err.hidden = false;
        return;
    }
    const data = {text};
    if (kind === 'exp') data.revision = lookup(kind, id).revision;
    footBusy = true;
    box.querySelectorAll('textarea,button').forEach(el => el.disabled = true);
    try {
        const result = await post(kind, encodeURIComponent(id) + '/footnote', data);
        closeFoot(box);
        paint(kind, id, result, true);
        toast('已追加補充', () => undoFoot(kind, id, result.undo_token));
    } catch (e) {
        err.textContent = '沒補上：' + e.message;
        err.hidden = false;
        box.querySelectorAll('textarea,button').forEach(el => el.disabled = false);
    } finally {
        footBusy = false;
    }
}

async function undoFoot(kind, id, token) {
    if (footBusy) return;
    footBusy = true;
    hideToast();
    try {
        paint(kind, id, await post(kind, 'footnote/undo', {token}));
        toast('已拿掉剛補的那條');
    } catch (e) {
        toast('沒有拿掉：' + e.message);
    } finally {
        footBusy = false;
    }
}

async function removeFoot(btn) {
    if (footBusy) return;
    const id = btn.closest('[data-fid]').dataset.fid, item = lookup('exp', id);
    const index = Number(btn.dataset.index), note = item?.notes?.[index];
    if (!note || !cards.get(item)?.contains(btn)) return;
    const now = Date.now();
    clearTimeout(btn.resetTimer);
    // 搜尋可能暫時把卡片移出頁面，計時器若延後執行也要重新確認。
    const reset = () => {
        btn.textContent = '拿掉';
        btn.deadline = 0;
    };
    if (!(btn.deadline > now)) {
        btn.textContent = '確定拿掉？';
        btn.deadline = now + 4000;
        btn.resetTimer = setTimeout(reset, 4000);
        return;
    }
    reset();
    footBusy = true;
    btn.disabled = true;
    try {
        const result = await post('exp', encodeURIComponent(id) + '/footnote/remove', {
            revision: item.revision, index, line: note.line
        });
        paint('exp', id, result);
        toast('已拿掉補充，舊版保留在經歷歷史');
    } catch (e) {
        toast('沒有拿掉：' + e.message);
    } finally {
        btn.disabled = false;
        footBusy = false;
    }
}

document.addEventListener('click', e => {
    const btn = e.target.closest('.fadd,.fbox button,.fremove');
    if (!btn || btn.disabled) return;
    if (btn.classList.contains('fremove')) removeFoot(btn);
    else if (btn.classList.contains('fadd')) openFoot(btn);
    else if (btn.classList.contains('go')) sendFoot(btn.closest('.fbox'));
    else closeFoot(btn.closest('.fbox'));
});
document.addEventListener('input', e => {
    const t = e.target;
    if (t.matches('.fbox textarea')) t.closest('.fbox').querySelector('.fcount').textContent = t.value.trim().length + '／500';
});
document.addEventListener('keydown', e => {
    const t = e.target;
    if (!t.matches?.('.fbox textarea') || t.disabled) return;
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        sendFoot(t.closest('.fbox'));
    } else if (e.key === 'Escape') closeFoot(t.closest('.fbox'));
});

const KIND={event:'事件',state:'狀態',plan:'計畫',preference:'偏好'},SENS={'一般':'s-normal','敏感':'s-sens','高度敏感':'s-high'},EX_PER=50;
let exItems=[],exCat='',exPg=1,exState='';const PREF='偏好與習慣';
function profItems(){return [...document.querySelectorAll('#list article[data-id][data-project="user-profile"]')].map(a=>{const f=a.querySelector('.feet'),ts=+a.dataset.ts||0,
d=ts?new Date(ts*1000+8*3600e3).toISOString().slice(0,10):'';return {id:a.dataset.id,src:'mem',type:a.dataset.type,text:((a.querySelector('.mt .bd')||{}).textContent||'').trim(),
feet:null,feetH:f?f.outerHTML:'<div class="feet"></div>',nf:f?f.querySelectorAll('.foot').length:0,ft:f?f.textContent:'',category:PREF,sensitivity:'一般',
when:d?d.replace(/^(\d+)-0?(\d+)-0?(\d+)$/,'$1/$2/$3')+' 更新':'',sort_date:d}})}
const nFeet=x=>x.feet?x.feet.length:(x.nf||0),feetText=x=>x.feet?x.feet.join(' '):(x.ft||'');
async function exLoad(){if(exState)return;exState='loading';let ex=[],warn='';
try{const r=await fetch('/board/api/experience',{cache:'no-store',headers:{Accept:'application/json'}});
if(r.status===404)warn='經歷區要等伺服器更新後才看得到，現在只列共用記憶裡關於你的筆記。';
else{const j=await r.json().catch(()=>({error:'讀不到資料（'+r.status+'）'}));if(!r.ok)throw new Error(j.error||r.status);ex=j.items||[]}}
catch(e){warn='讀不到經歷區（'+e.message+'），現在只列共用記憶裡關於你的筆記。'}
exItems=ex.concat(profItems());exState='ok';Q('#exWarn').textContent=warn;Q('#exWarn').hidden=!warn;
Q('#exN').textContent=String(exItems.length);exCats();exStats();exRender()}
function exCats(){const n={};exItems.forEach(x=>{const c=x.category||'未分類';n[c]=(n[c]||0)+1});
const cats=Object.keys(n).sort((a,b)=>n[b]-n[a]||a.localeCompare(b,'zh-Hant'));
Q('#exCats').innerHTML=['<button type="button" class="olb'+(exCat?'':' on')+'" data-cat="" aria-pressed="'+!exCat+'"><span>全部分類</span><b>'+exItems.length+'</b></button>']
.concat(cats.map(c=>'<button type="button" class="olb'+(exCat===c?' on':'')+'" data-cat="'+esc(c)+'" aria-pressed="'+(exCat===c)+'" title="'+esc(c)+'：'+n[c]+' 條"><span>'+esc(c)+'</span><b>'+n[c]+'</b></button>')).join('');exSensOl()}
// 2.16.3 敏感度：經歷區資料有「敏感度」欄位才列（只有共用記憶的偏好筆記時不列）；點了跟上面的「依敏感度」選單同步
function exSensOl(){const box=Q('#exSensOl'),h=Q('#exSensH'),has=exItems.some(x=>x.src!=='mem'&&x.sensitivity);box.hidden=h.hidden=!has;if(!has){box.innerHTML='';return}
const cur=Q('#exSens').value,L=['一般','敏感','高度敏感'].filter(s=>exItems.some(x=>x.sensitivity===s)),b=(v,lb,n)=>'<button type="button" class="olb'+(cur===v?' on':'')+'" data-sens="'+esc(v)+'" aria-pressed="'+(cur===v)+'"><span>'+esc(lb)+'</span><b>'+n+'</b></button>';
box.innerHTML=[b('','全部敏感度',exItems.length)].concat(L.map(s=>b(s,s,exItems.filter(x=>x.sensitivity===s).length))).join('')}
function exStats(){if(exState!=='ok')return;const c=s=>exItems.filter(x=>x.sensitivity===s).length;
const pref=exItems.filter(x=>x.src==='mem').length;
Q('#exStat').innerHTML='<span>共 <b>'+exItems.length+'</b> 條</span><span>經歷 <b>'+(exItems.length-pref)+'</b></span><span>偏好筆記 <b>'+pref+'</b></span><span>敏感 <b>'+c('敏感')+'</b></span><span>高度敏感 <b>'+c('高度敏感')+'</b></span><span>你補充過 <b>'+exItems.filter(x=>nFeet(x)).length+'</b> 條</span>'}
function exCard(x){const hide=x.sensitivity==='高度敏感'&&!expanded.has(x);
let h='<article class="mem ex '+(SENS[x.sensitivity]||'s-sens')+'" data-fid="'+esc(x.id)+'"'+(x.src==='mem'?'':' data-fkind="exp"')+'><div class="content"><div class="mh"><span class="who">'+esc(x.category||'未分類')+'</span><span class="tag">'+esc(x.when||'時間不明')+'</span>'
+(x.src==='mem'?'<span class="tag">共用記憶・'+(x.type==='decision'?'決策':'筆記')+'</span>':'')+(KIND[x.kind]?'<span class="tag">'+KIND[x.kind]+'</span>':'')+(x.sensitivity&&x.sensitivity!=='一般'?'<span class="tag sens'+(x.sensitivity==='高度敏感'?' high':'')+'">'+esc(x.sensitivity)+'</span>':'')
+(x.confidence==='摘要待核查'?'<span class="tag">還沒核對原句</span>':'')+'</div>';
if(hide)h+='<div class="exhid">高度敏感，內容先收起來。<button type="button" class="exshow" data-id="'+esc(x.id)+'">顯示內容</button></div>';
else h+='<div class="mt"><div class="bd">'+esc(x.text)+'</div>'+feetOf(x)+'</div><button class="fadd" type="button">＋ 追加補充</button>';
return h+'</div></article>'}
function exRender(reset){if(exState!=='ok')return;if(reset)exPg=1;const k=Q('#exQ').value.trim().toLowerCase(),sens=Q('#exSens').value,feet=Q('#exFeet').value,asc=Q('#exSo').value==='asc';
const m=exItems.filter(x=>(!exCat||(x.category||'未分類')===exCat)&&(!sens||x.sensitivity===sens)&&(!feet||nFeet(x))
&&(!k||[x.text,x.when,x.category,feetText(x)].join(' ').toLowerCase().includes(k)));
m.sort((a,b)=>{const p=a.sort_date||'',q=b.sort_date||'';if(!p||!q)return (!p)-(!q);return asc?p.localeCompare(q):q.localeCompare(p)});// 不知道時間的永遠排最後
const pages=Math.max(1,Math.ceil(m.length/EX_PER));exPg=Math.min(exPg,pages);
const list = Q('#exList');
if (m.length) list.replaceChildren(...m.slice((exPg-1)*EX_PER,exPg*EX_PER).map(cardFor));
else list.innerHTML = '<p class="empty">沒有符合條件的經歷</p>';
exSensOl();Q('#exCnt').textContent='符合 '+m.length+' / '+exItems.length+' 條';Q('#exPage').textContent=exPg+' / '+pages+' 頁';Q('#exPrev').disabled=exPg===1;Q('#exNext').disabled=exPg===pages}
for(const id of ['exQ','exSens','exFeet','exSo']) Q('#'+id).addEventListener('input', () => exRender(true));
Q('#exRs').addEventListener('click',()=>{Q('#exQ').value='';Q('#exSens').value='';Q('#exFeet').value='';Q('#exSo').value='desc';exCat='';exCats();exRender(true)});
Q('#exPrev').addEventListener('click', () => {exPg--; exRender(); Q('#ex').scrollIntoView()});
Q('#exNext').addEventListener('click', () => {exPg++; exRender(); Q('#ex').scrollIntoView()});
Q('#exCats').addEventListener('click',e=>{const b=e.target.closest('button[data-cat]');if(!b)return;exCat=b.dataset.cat;exCats();exRender(true);
const f=Q('#exCats button[data-cat="'+CSS.escape(exCat)+'"]');if(f)f.focus({preventScroll:true})});
Q('#exSensOl').addEventListener('click',e=>{const b=e.target.closest('button[data-sens]');if(!b)return;Q('#exSens').value=b.dataset.sens;exRender(true);
const f=Q('#exSensOl button[data-sens="'+CSS.escape(b.dataset.sens)+'"]');if(f)f.focus({preventScroll:true})});
Q('#exList').addEventListener('click', e => {
    const btn = e.target.closest('.exshow');
    if (!btn) return;
    const item = lookup('exp', btn.dataset.id);
    expanded.add(item);
    cards.delete(item);
    const card = cardFor(item);
    btn.closest('article').replaceWith(card);
    card.querySelector('.fadd').focus({preventScroll:true});
});
return exLoad;
};
