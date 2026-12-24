const ARABIC_DAYS_JS = ['الأحد','الإثنين','الثلاثاء','الأربعاء','الخميس','الجمعة','السبت'];
const WEEKEND_DOW = [5, 6]; // Friday, Saturday (Date.getDay())

let logbookTypes = [];
let currentEmployees = [];
let currentPeriodId = null;
let currentDays = [];
let currentTypeId = null;
let currentExtra = {};
let summaryEmpId = null;
let currentScan = null;      // machine data for the grid: {covered:Set, employees:{id:{exempt,days,overrides}}}
let scanPendingFile = null;  // machine file read in the preview, re-sent on save
let currentPeriod = null;    // saved sheet shown in the grid (status, can_edit, actions) - null = not saved yet
let gridDirty = false;       // grid changed since the last load/save
let gridContext = null;      // what the shown grid was built for: {typeId, start, end, title, mode}

// ---------- helpers ----------
function $(sel){ return document.querySelector(sel); }
function $all(sel){ return Array.from(document.querySelectorAll(sel)); }
function pad(n){ return String(n).padStart(2,'0'); }

// ---------- permissions ----------
// The server enforces every rule; this only hides what the user can't use.
const CAN = new Set(window.ME.can);
function can(cap){ return CAN.has(cap); }

function applyPermissions(){
  $all('[data-need]').forEach(el => { if (!can(el.dataset.need)) el.classList.add('hidden'); });
  $all('[data-need-not]').forEach(el => { if (can(el.dataset.needNot)) el.classList.add('hidden'); });
}

// A session that expired (or was ended by a password reset) sends every API
// call back to the login page instead of failing silently.
const _fetch = window.fetch.bind(window);
window.fetch = async (url, opts = {}) => {
  // The server only accepts changes carrying this header (a page on another
  // site can't add it), so it's added to every non-GET request here.
  if ((opts.method || 'GET').toUpperCase() !== 'GET'){
    opts = {...opts, headers: {...(opts.headers || {}), 'X-Requested-With': 'fetch'}};
  }
  const res = await _fetch(url, opts);
  if (res.status === 401){
    window.location = '/login?next=' + encodeURIComponent(location.pathname);
    throw new Error('not logged in');
  }
  return res;
};

// POST/PUT JSON and surface the server's Arabic error message on failure
// (e.g. duplicate name, blank name, negative number) instead of silently
// doing nothing or showing a generic error.
async function sendJSON(url, method, body){
  const res = await fetch(url, {
    method,
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify(body)
  });
  let data = null;
  try { data = await res.json(); } catch (e) { /* no body / not JSON */ }
  if (!res.ok){
    alert((data && data.error) ? data.error : 'حدث خطأ غير متوقع');
  }
  return {ok: res.ok, data};
}
// The body as JSON, or {} when the server sent something else (an error page).
async function readJSON(res){
  try { return await res.json(); } catch (e) { return {}; }
}

function esc(s){
  const div = document.createElement('div');
  div.textContent = s == null ? '' : String(s);
  return div.innerHTML;
}
function isoOf(d){ return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}`; }
function fmtDMY(d){ return `${pad(d.getDate())}/${pad(d.getMonth()+1)}`; }
function addDays(iso, n){ const d = new Date(iso + 'T00:00:00'); d.setDate(d.getDate() + n); return isoOf(d); }
// Same rule as the server's monthly_end: day before the same date next month,
// or the end of next month when it's too short (Jan 30/31 -> end of February).
function monthlyEnd(iso){
  const d = new Date(iso + 'T00:00:00');
  const lastOfNext = new Date(d.getFullYear(), d.getMonth() + 2, 0).getDate();
  if (d.getDate() > lastOfNext) return isoOf(new Date(d.getFullYear(), d.getMonth() + 1, lastOfNext));
  return isoOf(new Date(d.getFullYear(), d.getMonth() + 1, d.getDate() - 1));
}

function buildDayList(startIso, endIso){
  const days = [];
  let d = new Date(startIso + 'T00:00:00');
  const end = new Date(endIso + 'T00:00:00');
  while (d <= end){
    days.push({ iso: isoOf(d), dow: d.getDay(), label: ARABIC_DAYS_JS[d.getDay()] });
    d.setDate(d.getDate() + 1);  // calendar step: adding 24h repeats/skips a day when summer time starts/ends
  }
  return days;
}

// ---------- tabs ----------
$all('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    $all('.tab-btn').forEach(b => b.classList.remove('active'));
    $all('.tab-panel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    $('#tab-' + btn.dataset.tab).classList.add('active');
    if (btn.dataset.tab === 'entry' && sheetOpen()) closeSheet();
    if (btn.dataset.tab === 'workers'){ loadWorkersTab(); initPayroll(); }
    if (btn.dataset.tab === 'scan') initScanTab();
    if (btn.dataset.tab === 'users') loadUsers();
    if (btn.dataset.tab === 'todo') loadTodo();
  });
});

// ---------- logbook types ----------
async function loadTypes(){
  const res = await fetch('/api/logbook_types');
  logbookTypes = await res.json();
  const manageSelect = $('#manageTypeSelect');
  const keepManage = manageSelect.value;
  manageSelect.innerHTML = '';
  logbookTypes.forEach(t => {
    const kindLabel = t.period_kind === 'biweekly' ? 'أسبوعين' : 'شهري';
    const opt1 = document.createElement('option');
    opt1.value = t.id;
    opt1.textContent = `${t.name} (${kindLabel})`;
    manageSelect.appendChild(opt1);
  });
  if (keepManage && logbookTypes.some(t => String(t.id) === keepManage)) manageSelect.value = keepManage;
  if (logbookTypes.length){
    currentTypeId = logbookTypes[0].id;
    loadEmployeesForManage();
  }
  renderTypesList();
  renderBulkSections();
}

function renderTypesList(){
  const ul = $('#typesList');
  ul.innerHTML = '';
  // the group names already used, offered while typing
  $('#groupNames').innerHTML = [...new Set(logbookTypes.map(t => t.group_name).filter(Boolean))]
    .map(g => `<option value="${esc(g)}"></option>`).join('');
  logbookTypes.forEach(t => {
    const li = document.createElement('li');

    const nameInput = document.createElement('input');
    nameInput.type = 'text';
    nameInput.value = t.name;
    nameInput.style.flex = '2';

    const kindSelect = document.createElement('select');
    ['biweekly', 'monthly'].forEach(kind => {
      const opt = document.createElement('option');
      opt.value = kind;
      opt.textContent = kind === 'biweekly' ? 'أسبوعين' : 'شهري';
      if (kind === t.period_kind) opt.selected = true;
      kindSelect.appendChild(opt);
    });

    const groupInput = document.createElement('input');
    groupInput.type = 'text';
    groupInput.value = t.group_name || '';
    groupInput.placeholder = 'المجموعة (اختياري)';
    groupInput.setAttribute('list', 'groupNames');
    groupInput.style.flex = '1';

    const saveTypeBtn = document.createElement('button');
    saveTypeBtn.textContent = 'حفظ';
    saveTypeBtn.addEventListener('click', async () => {
      const {ok} = await sendJSON(`/api/logbook_types/${t.id}`, 'PUT',
        {name: nameInput.value, period_kind: kindSelect.value, group_name: groupInput.value});
      if (ok) await loadTypes();
    });

    const delBtn = document.createElement('button');
    delBtn.textContent = 'حذف القسم';
    delBtn.addEventListener('click', async () => {
      if (!confirm(`تحذير: حذف قسم "${t.name}" هيحذف معه كل موظفيه وكل الفترات والسجلات المحفوظة الخاصة بهم نهائياً ومينفعش ترجعها. متأكد؟`)) return;
      const res = await fetch(`/api/logbook_types/${t.id}`, {method:'DELETE'});
      if (!res.ok){ alert((await readJSON(res)).error || 'مقدرتش أمسح القسم'); return; }
      await loadTypes();
    });

    li.appendChild(nameInput);
    li.appendChild(kindSelect);
    li.appendChild(groupInput);
    li.appendChild(saveTypeBtn);
    if (can('sections')) li.appendChild(delBtn);  // whole sections: مدير / مشرف عام with every section
    ul.appendChild(li);
  });
  if (!logbookTypes.length){
    const li = document.createElement('li');
    li.className = 'hint';
    li.textContent = 'لا يوجد أقسام بعد';
    ul.appendChild(li);
  }
}

// Before replacing an open grid that has unsaved edits.
function okToDiscard(){
  return !gridDirty || confirm('الجدول المفتوح فيه تعديلات متحفظتش - هتضيع لو كملت. تكمل؟');
}
window.addEventListener('beforeunload', e => {
  if (gridDirty){ e.preventDefault(); e.returnValue = ''; }
});

// ---------- grid ----------
// Loading the grid (or downloading a blank template) never touches the
// database by itself - a period row is only ever created the moment the
// admin presses "حفظ البيانات", or the moment a filled template is imported.
// That way nothing gets saved just from browsing/generating a form.
$('#loadGridBtn').addEventListener('click', async () => {
  const sel = bulkSelected();
  if (sel.length !== 1){ alert('اختر قسم واحد بس عشان تكتب جدوله على الشاشة'); return; }
  const typeId = sel[0].value;
  const start = sel[0].dataset.kind === 'biweekly' ? $('#bulkBiStart').value : $('#bulkMoStart').value;
  const end = $('#bulkEnd').value;
  if (!start || !end){ alert('اختر تاريخ البداية والنهاية أولاً'); return; }
  if (end < start){ alert('تاريخ النهاية لازم يكون بعد تاريخ البداية'); return; }
  if (!okToDiscard()) return;
  const title = $('#bulkTitle').value.trim();
  const saved = (await readJSON(await fetch('/api/periods'))) || [];
  const same = Array.isArray(saved) && saved.find(p => String(p.logbook_type_id) === String(typeId)
    && p.start_date === start && p.end_date === end && (p.title || '') === title);
  if (same){
    // a blank grid saved over it would wipe what's there - open the saved one
    alert('الفترة دي متسجلة قبل كده - هفتحلك السجل المحفوظ بدل جدول فاضي.');
    gridDirty = false;
    openPeriod(same.id);
    return;
  }
  const empRes = await fetch(`/api/logbook_types/${typeId}/employees`);
  currentEmployees = await empRes.json();
  if (!currentEmployees.length){
    alert('لا يوجد موظفون مضافون لهذا القسم بعد. أضفهم من تبويب "إدارة الموظفين"');
    return;
  }
  currentPeriodId = null;
  currentPeriod = null;
  gridContext = {typeId, start, end, title, mode: 'new'};
  currentDays = buildDayList(start, end);
  currentExtra = {};
  renderTable({});
  showSheet('entry');
  $('#exportBtn').classList.add('hidden');
  setGridInfo('جدول جديد - لسه متسجّلش، اضغط "حفظ البيانات" تحت');
  $('#saveStatus').textContent = '';
});

// ---------- one open sheet at a time, shown on its own ----------
// While a sheet is open (from "السجل المحفوظ", "المطلوب مني" or typed by hand)
// only the sheet shows - the forms/import cards are hidden - with "رجوع"
// back to where it was opened from.
let sheetReturnTo = null;
const BACK_LABELS = {todo: 'رجوع لسراكى', entry: 'رجوع للنماذج'};

function sheetOpen(){ return !$('#gridWrap').classList.contains('hidden'); }

function showSheet(returnTo){
  sheetReturnTo = returnTo || 'entry';
  $('#gridBackBtn').textContent = '← ' + (BACK_LABELS[sheetReturnTo] || BACK_LABELS.entry);
  $('#entryForms').classList.add('hidden');
  $('#gridWrap').classList.remove('hidden');
  $all('.tab-btn').forEach(b => b.classList.remove('active'));
  $all('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelector('.tab-btn[data-tab="entry"]').classList.add('active');
  $('#tab-entry').classList.add('active');
  window.scrollTo(0, 0);
}

// Close the sheet (asks first if there are unsaved changes). false = stayed open.
function closeSheet(){
  if (!okToDiscard()) return false;
  gridDirty = false;
  gridContext = null; currentPeriodId = null; currentPeriod = null;
  $('#gridWrap').classList.add('hidden');
  $('#entryForms').classList.remove('hidden');
  return true;
}

$('#gridBackBtn').addEventListener('click', () => {
  const target = sheetReturnTo;
  if (!closeSheet()) return;
  if (target && target !== 'entry') document.querySelector(`.tab-btn[data-tab="${target}"]`).click();
});

// Title of the grid: which section and dates it shows (the grid is tied to
// these, whatever is ticked above later).
function setGridInfo(state){
  const t = logbookTypes.find(x => String(x.id) === String(gridContext.typeId));
  $('#gridInfo').textContent = `${t ? t.name : ''} - من ${gridContext.start} إلى ${gridContext.end}` +
    (gridContext.title ? ` - ${gridContext.title}` : '') + (state ? ` (${state})` : '');
}

function splitIntoBlocks(days){
  // Periods under 20 days (e.g. the 14-day biweekly sheet) split into 2
  // stacked blocks per employee. Periods of 20+ days (a full month) split
  // into 3 stacked blocks of about 10 days each, so every employee's row
  // stays a readable width no matter how many days are in the month. Short
  // custom periods (a week or less) stay a single block - splitting them
  // could produce an empty block. Mirrors export.py's split_into_blocks exactly.
  const n = days.length;
  if (n <= 7) return [days];
  if (n < 20){
    const mid = Math.ceil(n / 2);
    return [days.slice(0, mid), days.slice(mid)];
  }
  const parts = 3;
  const base = Math.floor(n / parts);
  const rem = n % parts;
  const blocks = [];
  let idx = 0;
  for (let i = 0; i < parts; i++){
    const size = base + (i < rem ? 1 : 0);
    blocks.push(days.slice(idx, idx + size));
    idx += size;
  }
  return blocks;
}

const BLOCK_ORDINALS = ['الأول', 'الثاني', 'الثالث', 'الرابع', 'الخامس'];

function filenameFromDisposition(header){
  const star = /filename\*=UTF-8''([^;]+)/i.exec(header || '');
  if (star) return decodeURIComponent(star[1]);
  const plain = /filename="?([^";]+)"?/i.exec(header || '');
  return plain ? plain[1] : null;
}

// Saves an Excel export/template. In a normal browser (the server setup) it's
// a plain download. Inside the old desktop app the page fetches the file
// itself - so the login session goes with it - and hands the bytes to
// pywebview's Save dialog (Excel-only filter, so a renamed file keeps .xlsx).
async function triggerExcelDownload(url, fallbackName){
  if (window.pywebview && window.pywebview.api && window.pywebview.api.save_bytes){
    try {
      const res = await fetch(url);
      if (!res.ok){
        let msg = 'حدث خطأ أثناء تجهيز الملف';
        try { msg = (await res.json()).error || msg; } catch (e) { /* not JSON */ }
        alert(msg);
        return false;
      }
      const bytes = new Uint8Array(await res.arrayBuffer());
      let bin = '';
      for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
      const name = filenameFromDisposition(res.headers.get('Content-Disposition')) || fallbackName;
      const result = await window.pywebview.api.save_bytes(btoa(bin), name);
      if (result && result.ok) return true;
      if (result && result.cancelled) return false;
      alert('حدث خطأ أثناء حفظ الملف' + (result && result.error ? (': ' + result.error) : ''));
      return false;
    } catch (e){
      alert('حدث خطأ أثناء حفظ الملف');
      return false;
    }
  }
  return downloadFile(url, fallbackName);
}

function buildBlockTable(days, attendance, blockLabel){
  const table = document.createElement('table');
  table.className = 'attn-block fit';

  if (blockLabel){
    const capRow = document.createElement('tr');
    const capTh = document.createElement('th');
    capTh.colSpan = 2 + days.length * 2;
    capTh.className = 'block-caption';
    capTh.textContent = blockLabel;
    capRow.appendChild(capTh);
    table.appendChild(capRow);
  }

  const theadRow1 = document.createElement('tr');
  theadRow1.innerHTML = '<th class="num-col">م</th><th class="name-col">الاسم</th>';
  days.forEach(day => {
    const th = document.createElement('th');
    th.textContent = day.label;
    th.colSpan = 2;
    if (WEEKEND_DOW.includes(day.dow)) th.classList.add('weekend-col');
    theadRow1.appendChild(th);
  });
  table.appendChild(theadRow1);

  const theadRow2 = document.createElement('tr');
  theadRow2.innerHTML = '<th class="num-col"></th><th class="name-col"></th>';
  days.forEach(day => {
    const th = document.createElement('th');
    th.textContent = fmtDMY(new Date(day.iso + 'T00:00:00'));
    th.colSpan = 2;
    if (WEEKEND_DOW.includes(day.dow)) th.classList.add('weekend-col');
    theadRow2.appendChild(th);
  });
  table.appendChild(theadRow2);

  const theadRow3 = document.createElement('tr');
  theadRow3.innerHTML = '<th class="num-col"></th><th class="name-col"></th>';
  days.forEach(day => {
    const th1 = document.createElement('th');
    th1.textContent = 'حضور';
    const th2 = document.createElement('th');
    th2.textContent = 'سهر';
    if (WEEKEND_DOW.includes(day.dow)){ th1.classList.add('weekend-col'); th2.classList.add('weekend-col'); }
    theadRow3.appendChild(th1);
    theadRow3.appendChild(th2);
  });
  table.appendChild(theadRow3);

  currentEmployees.forEach((emp, idx) => {
    const tr = document.createElement('tr');
    const tdNum = document.createElement('td');
    tdNum.textContent = idx + 1;
    const tdName = document.createElement('td');
    tdName.textContent = emp.name + (emp.active === 0 ? ' (اتشال من القسم)' : '');
    tdName.classList.add('name-cell');
    tr.appendChild(tdNum);
    tr.appendChild(tdName);

    days.forEach(day => {
      const isWeekend = WEEKEND_DOW.includes(day.dow);
      const saved = (attendance[emp.id] || {})[day.iso];

      const tdStatus = document.createElement('td');
      if (isWeekend) tdStatus.classList.add('weekend-col');
      const select = document.createElement('select');
      select.className = 'status-select';
      select.dataset.empId = emp.id;
      select.dataset.date = day.iso;
      // someone who works weekends (e.g. security) gets حضور on Fri/Sat and no blank -
      // except an old saved blank, kept so opening a sheet never changes it silently
      const weekendWorker = isWeekend && emp.works_weekends;
      const savedBlank = saved && !saved.status;
      if (!weekendWorker || savedBlank){
        const blankOpt = document.createElement('option');
        blankOpt.value = '';
        blankOpt.textContent = '—';
        select.appendChild(blankOpt);
      }
      // security (works weekends) also gets ا.امن on work days
      const allowedStatuses = weekendWorker ? window.WEEKEND_WORKER_STATUSES
        : (isWeekend ? window.WEEKEND_STATUSES
           : (emp.works_weekends ? window.STATUSES.concat(window.GUARD_STATUSES) : window.STATUSES));
      allowedStatuses.forEach(s => {
        const opt = document.createElement('option');
        opt.value = s;
        opt.textContent = s;
        select.appendChild(opt);
      });
      const savedStatus = saved ? (saved.status || '') : '';
      if (savedStatus && !allowedStatuses.includes(savedStatus)){
        // Old data using a status removed from the list (e.g. عطلة/اجازة بدون اجر) -
        // keep it visible/selected instead of silently discarding it.
        const oldOpt = document.createElement('option');
        oldOpt.value = savedStatus;
        oldOpt.textContent = `${savedStatus} (قديم)`;
        select.appendChild(oldOpt);
      }
      // nothing saved = empty (the fingerprint / the مشرف fill it day by day; days to come stay empty)
      select.value = saved ? savedStatus : '';
      select.dataset.orig = select.value;  // to send only what was changed
      tdStatus.appendChild(select);

      const tdHours = document.createElement('td');
      if (isWeekend) tdHours.classList.add('weekend-col');
      const input = document.createElement('input');
      input.type = 'number';
      input.step = '0.5';
      input.min = '0';
      input.className = 'hours-input';
      input.dataset.empId = emp.id;
      input.dataset.date = day.iso;
      input.value = saved && saved.sahar_hours != null ? saved.sahar_hours : '';
      input.dataset.orig = input.value;
      tdHours.appendChild(input);

      tr.appendChild(tdStatus);
      tr.appendChild(tdHours);
    });

    table.appendChild(tr);
  });

  return table;
}

function renderTable(attendance){
  const wrap = $('#attendanceTable');
  wrap.innerHTML = '';
  const blocks = splitIntoBlocks(currentDays);
  blocks.forEach((blockDays, i) => {
    const label = blocks.length > 1
      ? `الجزء ${BLOCK_ORDINALS[i] || (i+1)} : من ${fmtDMY(new Date(blockDays[0].iso+'T00:00:00'))} إلى ${fmtDMY(new Date(blockDays[blockDays.length-1].iso+'T00:00:00'))}`
      : null;
    wrap.appendChild(buildBlockTable(blockDays, attendance, label));
  });
  renderExtraTable();
  gridDirty = false;
  applyGridEditable();
  renderStatusBar();
  loadScanForGrid();
}

// A saved sheet is editable only in some statuses (e.g. a worker can't change
// what he already sent, nobody changes an approved sheet) - the server decides.
function gridEditable(){
  return currentPeriod ? currentPeriod.can_edit : can('enter');
}

function applyGridEditable(){
  const editable = gridEditable();
  $('#gridWrap').classList.toggle('readonly-mode', !editable);
  $all('#attendanceTable select, #attendanceTable input, #extraTable input').forEach(el => { el.disabled = !editable; });
  // العامل: حالة comes from the fingerprint and the مشرف - he writes سهر and the extras only
  if (window.ME.role === 'worker') $all('#attendanceTable select.status-select').forEach(el => {
    el.disabled = true;
    el.title = 'الحالة بيكتبها المشرف (ومن البصمة) - إنت بتكتب السهر والخصم والحافز والمواصلات والملاحظات';
  });
  $('#markAllPresentBtn').classList.toggle('hidden', window.ME.role === 'worker');
}

$('#gridWrap').addEventListener('change', e => {
  if (e.target.closest('#attendanceTable, #extraTable')) gridDirty = true;
});

function renderExtraTable(){
  const wrap = $('#extraTable');
  wrap.innerHTML = '';
  const table = document.createElement('table');
  table.className = 'attn-block extra-block';

  const capRow = document.createElement('tr');
  const capTh = document.createElement('th');
  capTh.colSpan = 6;
  capTh.className = 'block-caption';
  capTh.textContent = 'بيانات إضافية (لكل الفترة)';
  capRow.appendChild(capTh);
  table.appendChild(capRow);

  const headRow = document.createElement('tr');
  ['م', 'الاسم', 'خصم', 'حافز', 'مواصلات', 'ملاحظات'].forEach(label => {
    const th = document.createElement('th');
    th.textContent = label;
    headRow.appendChild(th);
  });
  table.appendChild(headRow);

  function numberInput(className, empId, value){
    const input = document.createElement('input');
    input.type = 'number';
    input.min = '0';
    input.step = '0.5';
    input.className = className;
    input.dataset.empId = empId;
    input.value = value != null ? value : '';
    input.dataset.orig = input.value;
    return input;
  }

  currentEmployees.forEach((emp, idx) => {
    const tr = document.createElement('tr');
    const tdNum = document.createElement('td');
    tdNum.textContent = idx + 1;
    const tdName = document.createElement('td');
    tdName.textContent = emp.name;
    tdName.classList.add('name-cell');

    const rec = currentExtra[emp.id] || {};

    const tdKhasm = document.createElement('td');
    tdKhasm.appendChild(numberInput('khasm-input', emp.id, rec.khasm));

    const tdHafez = document.createElement('td');
    tdHafez.appendChild(numberInput('hafez-input', emp.id, rec.hafez));

    const tdTransport = document.createElement('td');
    tdTransport.appendChild(numberInput('transport-input', emp.id, rec.transport));

    const tdNotes = document.createElement('td');
    const notesInput = document.createElement('input');
    notesInput.type = 'text';
    notesInput.className = 'notes-input';
    notesInput.dataset.empId = emp.id;
    notesInput.value = rec.notes || '';
    notesInput.dataset.orig = notesInput.value;
    tdNotes.appendChild(notesInput);

    tr.appendChild(tdNum);
    tr.appendChild(tdName);
    tr.appendChild(tdKhasm);
    tr.appendChild(tdHafez);
    tr.appendChild(tdTransport);
    tr.appendChild(tdNotes);
    table.appendChild(tr);
  });

  wrap.appendChild(table);
}

$('#markAllPresentBtn').addEventListener('click', () => {
  $all('#attendanceTable select.status-select').forEach(sel => {
    const date = sel.dataset.date;
    const day = currentDays.find(d => d.iso === date);
    const emp = currentEmployees.find(e => String(e.id) === sel.dataset.empId);
    if (date > isoOf(new Date())) return;  // never days that haven't come yet
    if (!WEEKEND_DOW.includes(day.dow) || (emp && emp.works_weekends)) sel.value = 'حضور';
  });
  gridDirty = true;
  applyScanMarks();
});

let saving = false;
$('#saveBtn').addEventListener('click', async () => {
  if (!currentEmployees.length || !currentDays.length || !gridContext){ alert('حمّل الجدول أولاً'); return; }
  if (saving) return;  // a second click while saving would save twice
  if (!currentPeriodId && gridContext.mode === 'import' && gridContext.existing &&
      !confirm('الفترة دي محفوظة قبل كده - الحفظ هيستبدل البيانات المحفوظة بمحتوى الملف. تكمل؟')) return;

  const attendance = [];
  $all('#attendanceTable select.status-select').forEach(sel => {
    const empId = Number(sel.dataset.empId);
    const date = sel.dataset.date;
    const hoursInput = document.querySelector(`#attendanceTable input.hours-input[data-emp-id="${empId}"][data-date="${date}"]`);
    // an opened sheet sends only what was changed, so another user's edit (or a reason saved
    // from تقرير البصمة) since it was opened isn't overwritten by this screen's old copy
    const onlyChanged = !!currentPeriodId;
    const statusChanged = !onlyChanged || sel.value !== sel.dataset.orig;
    const saharChanged = !onlyChanged || hoursInput.value !== hoursInput.dataset.orig;
    if (!saharChanged && (IS_WORKER || !statusChanged)) return;
    const entry = {employee_id: empId, date: date};
    if (saharChanged) entry.sahar_hours = hoursInput.value === '' ? null : Number(hoursInput.value);
    if (!IS_WORKER && statusChanged) entry.status = sel.value;  // العامل never sends حالة (the مشرف's / fingerprint's)
    attendance.push(entry);
  });
  const extraChanged = emp => ['khasm-input', 'hafez-input', 'transport-input', 'notes-input'].some(cls => {
    const el = document.querySelector(`#extraTable .${cls}[data-emp-id="${emp.id}"]`);
    return el.value !== el.dataset.orig;
  });
  const extra = currentEmployees.filter(emp => !currentPeriodId || extraChanged(emp)).map(emp => {
    const val = cls => document.querySelector(`#extraTable .${cls}[data-emp-id="${emp.id}"]`).value;
    return {
      employee_id: emp.id,
      khasm: val('khasm-input') === '' ? null : Number(val('khasm-input')),
      hafez: val('hafez-input') === '' ? null : Number(val('hafez-input')),
      transport: val('transport-input') === '' ? null : Number(val('transport-input')),
      notes: val('notes-input')
    };
  });

  saving = true;
  $('#saveBtn').disabled = true;
  $('#saveStatus').textContent = 'جارٍ الحفظ...';
  try {
    // the grid's own section/dates (gridContext), never the inputs as they are now
    const res = await fetch('/api/sheets', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        logbook_type_id: Number(gridContext.typeId), start_date: gridContext.start, end_date: gridContext.end,
        title: gridContext.title, mode: gridContext.mode, period_id: currentPeriodId, attendance, extra,
      }),
    });
    const data = await readJSON(res);
    if (!res.ok){
      const msg = data.error || 'حدث خطأ أثناء الحفظ - متسجلش حاجة';
      $('#saveStatus').textContent = msg;
      alert(msg);
      if (res.status === 409 && data.period_id && confirm('تفتح السجل المحفوظ؟')){ gridDirty = false; openPeriod(data.period_id); }
      return;
    }
    currentPeriodId = data.id;
    currentPeriod = data;
    gridContext.mode = 'open';
    gridDirty = false;
    $('#saveStatus').textContent = 'تم الحفظ بنجاح ✓';
    setGridInfo('');
    await reloadGridFromServer();
    $('#exportBtn').classList.remove('hidden');
    await refreshPeriodState();
  } catch (e){
    $('#saveStatus').textContent = 'مقدرتش أوصل للسيرفر - متسجلش حاجة. جرّب تاني بعد شوية.';
  } finally {
    saving = false;
    $('#saveBtn').disabled = false;
  }
});

// Re-draw the open sheet from what the server stored (keeps the sheet open, scroll and the status line).
async function reloadGridFromServer(){
  if (!currentPeriodId) return;
  const res = await fetch(`/api/periods/${currentPeriodId}`);
  if (!res.ok) return;
  const data = await readJSON(res);
  const y = window.scrollY;
  currentEmployees = data.employees;
  currentExtra = data.extra || {};
  renderTable(data.attendance);
  window.scrollTo(0, y);
}

$('#exportBtn').addEventListener('click', () => {
  if (!currentPeriodId) return;
  if (gridDirty && !confirm('في تعديلات لسه متحفظتش - الطباعة هتطلع المحفوظ بس. تكمل؟')) return;
  printSheets([currentPeriodId]);
});

// ---------- السجلات: one list for everything ----------
// Sheets waiting for this user get a red dot and come first. The tick boxes
// work with every button above the list (send / approve / إلغاء الاعتماد / delete).
const IS_ACCOUNTANT = window.ME.role === 'accountant';
let listedSheets = new Map();

(function fillHistoryStatusFilter(){
  const sel = $('#historyStatusFilter');
  Object.entries(window.WORKFLOW.labels).forEach(([v, l]) => {
    const o = document.createElement('option'); o.value = v; o.textContent = l; sel.appendChild(o);
  });
  sel.addEventListener('change', loadTodo);
})();

function statusBadge(status, label){
  return `<span class="status-badge st-${esc(status)}">${esc(label || window.WORKFLOW.labels[status] || status)}</span>`;
}

function isTodo(p){
  // حسابات: approved since they last pressed "تم الاطلاع" (the server sends approved sheets only)
  if (IS_ACCOUNTANT) return p.status === 'approved' && (p.status_at || '') > (window.ME.seen_until || '');
  return WF.todo.includes(p.status);
}

async function fetchTodo(){
  const rows = await (await fetch('/api/periods')).json();
  return rows.filter(isTodo);
}

function setTodoCount(n){
  ['#todoCount', '#todoCountInline'].forEach(sel => {
    const el = $(sel);
    el.textContent = n;
    el.classList.toggle('hidden', !n);
  });
}

async function updateTodoCount(){
  setTodoCount((await fetchTodo()).length);
}

const TODO_HINTS = {
  worker: 'مستنيك: مسودات لسه متبعتتش، أو سجلات المشرف رجّعها لك (السبب في "آخر ملاحظة"). علّم عليها واضغط "إرسال للمشرف (المحدد)"، أو افتح السجل لو محتاج تصلّح.',
  supervisor: 'مستنيك: سجلات العمال بعتوها لك أو المشرف العام رجّعها لك. راجعها، وبعدين علّم عليها وابعتها للمشرف العام أو رجّعها للعامل.',
  general: 'مستنيك: سجلات المشرفين بعتوها لك أو المدير رجّعها لك. راجعها وعدّل لو محتاج، وبعدين علّم عليها وابعتها للاعتماد أو رجّعها للمشرف.',
  admin: 'مستنيك: سجلات مستنية الاعتماد. علّم على أي مجموعة سجلات واضغط "اعتماد (المحدد)"، أو علّم على سجلات معتمدة واضغط "إلغاء الاعتماد (المحدد)".',
  accountant: 'اتعتمد جديد من آخر مرة ضغطت "تم الاطلاع". تقرير المرتبات الكامل في تبويب "التقارير".',
};

const byNewest = (a, b) => (b.status_at || '').localeCompare(a.status_at || '') || b.id - a.id;

async function loadTodo(){
  $('#todoHint').textContent = TODO_HINTS[window.ME.role] || '';
  const all = await (await fetch('/api/periods')).json();
  listedSheets = new Map(all.map(p => [p.id, p]));
  const mine = all.filter(isTodo).sort(byNewest);
  setTodoCount(mine.length);
  const filter = $('#historyStatusFilter').value;
  const rows = [...mine, ...all.filter(p => !isTodo(p)).sort(byNewest)]
    .filter(p => !filter || (filter === '__mine' ? isTodo(p) : p.status === filter));
  const picks = true;  // حسابات too: tick to print
  if (!monthPeriodsLoaded) await loadMonthPeriods();

  const table = $('#historyTable');
  table.innerHTML = `<thead><tr>${picks ? '<th><input type="checkbox" id="historyAll" title="تحديد الكل"></th>' : ''}` +
    '<th>القسم</th><th>الملاحظة</th><th>الفترة</th><th>الحالة</th><th>آخر ملاحظة</th><th>آخر تحديث</th><th>إجراءات</th></tr></thead>';
  const cols = picks ? 8 : 7;
  if (!rows.length){
    const empty = document.createElement('tbody');
    empty.innerHTML = `<tr><td colspan="${cols}" class="hint">${filter === '__mine' ? 'مفيش حاجة مستنياك دلوقتي ✓' : 'مفيش سجلات'}</td></tr>`;
    table.appendChild(empty);
  }
  // one group per month period (newest first), anything else at the bottom
  const groups = new Map();
  rows.forEach(p => {
    const g = sheetGroup(p);
    if (!groups.has(g.key)) groups.set(g.key, {...g, rows: []});
    groups.get(g.key).rows.push(p);
  });
  const ordered = [...groups.values()].sort((a, b) => b.sort.localeCompare(a.sort));
  ordered.forEach((g, gi) => {
    const tbody = document.createElement('tbody');
    tbody.className = 'sheet-group';
    const open = historyOpen.has(g.key) || (!historyOpenTouched.has(g.key) && gi === 0);
    tbody.classList.toggle('closed', !open);
    const todoN = g.rows.filter(isTodo).length;
    const head = document.createElement('tr');
    head.className = 'group-head';
    head.innerHTML = (picks ? '<td><input type="checkbox" class="group-pick" title="تحديد سجلات المجموعة دي"></td>' : '') +
      `<td colspan="${cols - (picks ? 1 : 0)}"><span class="group-arrow"></span> <b>${esc(g.title)}</b>` +
      `${g.sub ? ` <span class="hint">${esc(g.sub)}</span>` : ''} <span class="hint">(${g.rows.length} سجل)</span>` +
      `${todoN ? ` <span class="todo-count">${todoN}</span>` : ''}</td>`;
    head.addEventListener('click', e => {
      if (e.target.closest('input')) return;
      const nowOpen = tbody.classList.toggle('closed') === false;
      historyOpenTouched.add(g.key);
      if (nowOpen) historyOpen.add(g.key); else historyOpen.delete(g.key);
    });
    if (picks) head.querySelector('.group-pick').addEventListener('change', e => {
      tbody.querySelectorAll('.history-pick').forEach(c => { c.checked = e.target.checked; });
    });
    tbody.appendChild(head);
    g.rows.forEach(p => tbody.appendChild(historyRow(p, picks)));
    table.appendChild(tbody);
  });
  if (picks) $('#historyAll').addEventListener('change', e => { $all('.history-pick, .group-pick').forEach(c => { c.checked = e.target.checked; }); });
  renderListActions(mine, rows);
}

// Which group a sheet is listed under: الفترة الأولى / التانية of a month. 2-week
// sections: the period it overlaps most; monthly sections: always التانية. Every
// sheet lands in a period (no "other" group): a sheet on dates that aren't a set
// period goes to the one it mostly covers; with no set month around it, by its
// end date's calendar month (2-week: up to the 15th = الأولى).
const ARABIC_MONTHS = ['يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر', 'ديسمبر'];
const historyOpen = new Set(), historyOpenTouched = new Set();  // groups opened / closed by hand (kept on refresh)
function periodGroup(month, which){
  const [y, mo] = month.split('-').map(Number);
  const name = `${ARABIC_MONTHS[mo - 1]} ${y}`;
  const m = MONTH_PERIODS[month];
  const f = iso => fmtDMY(new Date(iso + 'T00:00:00'));
  const sub = !m ? '' : which === 1 ? `(الأسبوعين ${f(m.p1_start)} - ${f(m.p1_end)})`
    : `(الأسبوعين ${f(m.p2_start)} - ${f(m.p2_end)}، الشهري ${f(m.p1_start)} - ${f(m.p2_end)})`;
  return {key: `${month}|${which}`, sort: `${month}|${which}`,
          title: `${name} - ${which === 1 ? 'الفترة الأولى' : 'الفترة التانية'}`, sub};
}
function sheetGroup(p){
  const days = (a, b) => Math.round((new Date(b + 'T00:00:00') - new Date(a + 'T00:00:00')) / 86400000) + 1;
  const overlap = (s, e) => Math.max(0, days(p.start_date < s ? s : p.start_date, p.end_date > e ? e : p.end_date));
  let best = null, bestDays = 0;
  for (const m of Object.values(MONTH_PERIODS)){
    const options = p.period_kind === 'monthly' ? [[2, m.p1_start, m.p2_end]]
      : [[1, m.p1_start, m.p1_end], [2, m.p2_start, m.p2_end]];
    for (const [which, s, e] of options){
      const n = overlap(s, e);
      if (n > bestDays || (n === bestDays && n > 0 && best && `${m.month}|${which}` > best.key)){
        best = periodGroup(m.month, which);
        bestDays = n;
      }
    }
  }
  if (best) return best;
  // no set month around these dates: the calendar month it ends in
  const month = p.end_date.slice(0, 7);
  return periodGroup(month, p.period_kind === 'monthly' || Number(p.end_date.slice(8, 10)) > 15 ? 2 : 1);
}

function historyRow(p, picks){
    const todo = isTodo(p);
    const tr = document.createElement('tr');
    if (todo) tr.className = 'is-todo';
    tr.innerHTML = `
      ${picks ? `<td><input type="checkbox" class="history-pick" value="${p.id}"></td>` : ''}
      <td>${todo ? '<span class="todo-dot" title="مستنيك"></span>' : ''}${esc(p.type_name)}</td>
      <td>${esc(p.title || '')}</td>
      <td>${esc(p.start_date)} إلى ${esc(p.end_date)}</td>
      <td>${statusBadge(p.status, p.status_label)}</td>
      <td>${esc(p.status_note || '')}</td>
      <td class="hint">${esc(p.status_at || '')}${p.status_by ? `<br>${esc(p.status_by)}` : ''}</td>
      <td></td>
    `;
    const tdActions = tr.querySelector('td:last-child');

    const openBtn = document.createElement('button');
    openBtn.textContent = p.can_edit ? 'فتح / تعديل' : 'عرض';
    openBtn.addEventListener('click', () => openPeriod(p.id));
    tdActions.appendChild(openBtn);

    const printBtn = document.createElement('button');
    printBtn.textContent = '🖨 طباعة / PDF';
    printBtn.className = 'secondary';
    printBtn.addEventListener('click', () => printSheets([p.id]));
    tdActions.appendChild(printBtn);

    if (p.can_delete){
      const delBtn = document.createElement('button');
      delBtn.textContent = 'حذف';
      delBtn.className = 'danger';
      delBtn.addEventListener('click', async () => {
        const warn = p.status === 'approved' ? '\nتنبيه: السجل ده معتمد.' : '';
        if (!confirm(`حذف سجل ${p.type_name} (${p.start_date} إلى ${p.end_date}) نهائياً؟${warn}\nمش هيرجع إلا من النسخة الاحتياطية.`)) return;
        const res = await fetch(`/api/periods/${p.id}`, {method:'DELETE'});
        if (!res.ok) alert((await readJSON(res)).error || 'مقدرتش أمسح السجل');
        loadTodo();
      });
      tdActions.appendChild(delBtn);
    }
    return tr;
}

// The buttons above the list: each works on the ticked sheets it applies to.
function renderListActions(mine, rows){
  const box = $('#todoActions');
  box.innerHTML = '';
  if (rows.length){
    const pr = Object.assign(document.createElement('button'), {className: 'secondary', textContent: '🖨 طباعة / PDF (المحدد)'});
    pr.addEventListener('click', () => {
      const picked = pickedSheets();
      if (!picked.length){ alert('علّم على السراكى اللي عايز تطبعها الأول (المربع جنب كل سركى)'); return; }
      printSheets(picked.map(p => p.id));
    });
    box.appendChild(pr);
  }
  if (IS_ACCOUNTANT){
    if (!mine.length) return;
    const seenBtn = Object.assign(document.createElement('button'), {className: 'primary', textContent: 'تم الاطلاع على الكل'});
    seenBtn.addEventListener('click', async () => {
      const {ok, data} = await sendJSON('/api/me/seen', 'POST', {});
      if (ok){ window.ME.seen_until = data.seen_until; loadTodo(); }
    });
    box.appendChild(seenBtn);
    return;
  }
  Object.entries(WF.actions).forEach(([a, spec]) => {
    const b = document.createElement('button');
    b.textContent = `${spec.label} (المحدد)`;
    b.className = ['approve', 'send', 'forward', 'forward_admin'].includes(a) ? 'primary' : '';
    b.addEventListener('click', () => groupAction(a));
    box.appendChild(b);
  });
  if (rows.some(p => p.can_delete)){
    const del = Object.assign(document.createElement('button'), {className: 'danger', textContent: 'حذف المحدد'});
    del.addEventListener('click', deleteSelected);
    box.appendChild(del);
  }
}

function pickedSheets(){
  return $all('.history-pick:checked').map(c => listedSheets.get(Number(c.value))).filter(Boolean);
}

async function groupAction(action){
  const picked = pickedSheets();
  const label = WF.actions[action].label;
  if (!picked.length){ alert('علّم على السجلات الأول (المربع جنب كل سجل)'); return; }
  const fit = picked.filter(p => (p.actions || []).includes(action));
  if (!fit.length){ alert(`ولا سجل من المحدد ينفع معاه "${label}"`); return; }
  if (await runWorkflow(fit.map(p => p.id), action, picked.length - fit.length)) loadTodo();
}

// Print / PDF: the sheets laid out like the Excel export, one per page (A4 landscape).
// The browser's print window has "Save as PDF" as a printer.
async function printSheets(ids){
  const sheets = [];
  for (const id of ids){
    const res = await fetch(`/api/periods/${id}`);
    const d = await readJSON(res);
    if (!res.ok){ alert(d.error || 'حدث خطأ'); return; }
    sheets.push(d);
  }
  const f = iso => fmtDMY(new Date(iso + 'T00:00:00'));
  const pages = sheets.map(d => {
    const p = d.period;
    const days = buildDayList(p.start_date, p.end_date);
    const blocks = splitIntoBlocks(days);
    const typeName = (logbookTypes.find(t => t.id === p.logbook_type_id) || {}).name || p.type_name || '';
    let html = `<div class="page"><div class="head"><div><b>شركة نموذجية</b></div>` +
      `<div class="title">سركى ${esc(typeName)}${p.title ? ' - ' + esc(p.title) : ''}</div>` +
      `<div>من ${f(p.start_date)} إلى ${f(p.end_date)}</div></div>` +
      (p.status === 'approved' ? `<div class="ok">معتمد</div>`
        : `<div class="warn">غير معتمد - حالة السركى: ${esc(p.status_label || p.status)}</div>`);
    blocks.forEach((blockDays, bi) => {
      html += '<table class="grid">';
      if (blocks.length > 1) html += `<tr><th colspan="${2 + blockDays.length * 2}" class="cap">الجزء ${BLOCK_ORDINALS[bi] || bi + 1}: من ${f(blockDays[0].iso)} إلى ${f(blockDays[blockDays.length - 1].iso)}</th></tr>`;
      const wk = day => WEEKEND_DOW.includes(day.dow) ? ' class="we"' : '';
      html += '<tr><th rowspan="3">م</th><th rowspan="3" class="nm">الاسم</th>' + blockDays.map(day => `<th colspan="2"${wk(day)}>${day.label}</th>`).join('') + '</tr>';
      html += '<tr>' + blockDays.map(day => `<th colspan="2"${wk(day)}>${f(day.iso)}</th>`).join('') + '</tr>';
      html += '<tr>' + blockDays.map(day => `<th${wk(day)}>حضور</th><th${wk(day)}>سهر</th>`).join('') + '</tr>';
      d.employees.forEach((e, i) => {
        const att = d.attendance[e.id] || {};
        html += `<tr><td>${i + 1}</td><td class="nm">${esc(e.name)}</td>` + blockDays.map(day => {
          const c = att[day.iso] || {};
          return `<td${wk(day)}>${esc(c.status || '')}</td><td${wk(day)}>${c.sahar_hours != null ? c.sahar_hours : ''}</td>`;
        }).join('') + '</tr>';
      });
      html += '</table>';
    });
    const n = v => v ? v : '';
    html += '<table class="extra"><tr><th>م</th><th class="nm">الاسم</th><th>خصم</th><th>حافز</th><th>مواصلات</th><th>ملاحظات</th></tr>' +
      d.employees.map((e, i) => { const x = d.extra[e.id] || {};
        return `<tr><td>${i + 1}</td><td class="nm">${esc(e.name)}</td><td>${n(x.khasm)}</td><td>${n(x.hafez)}</td><td>${n(x.transport)}</td><td class="nt">${esc(x.notes || '')}</td></tr>`; }).join('') +
      '</table>';
    html += '<div class="sign"><span>المشرف: ....................</span><span>المشرف العام: ....................</span><span>المدير: ....................</span></div></div>';
    return html;
  });
  const title = sheets.length === 1 ? `سركى ${f(sheets[0].period.start_date)} - ${f(sheets[0].period.end_date)}` : `سراكى (${sheets.length})`;
  const doc = `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>${esc(title)}</title><style>
    @page{size:A4 landscape;margin:8mm}
    body{font-family:Tahoma,Arial,sans-serif;font-size:10px;color:#000;margin:0}
    .page{page-break-after:always} .page:last-child{page-break-after:auto}
    .head{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:3px}
    .title{font-size:14px;font-weight:bold}
    .warn{color:#c00000;font-weight:bold;margin:2px 0 4px} .ok{color:#1e7a44;font-weight:bold;margin:2px 0 4px}
    table{width:100%;border-collapse:collapse;margin-bottom:6px;table-layout:auto}
    th,td{border:1px solid #555;padding:2px 1px;text-align:center;white-space:nowrap}
    th{background:#e6e6e6} th.cap{text-align:right;background:#f2f2f2}
    .we{background:#eeeeee} td.nm,th.nm{text-align:right;padding:2px 4px}
    table.extra{width:auto;min-width:60%} td.nt{text-align:right;white-space:normal;min-width:180px}
    tr{page-break-inside:avoid}
    .sign{display:flex;justify-content:space-between;margin-top:14px;font-size:11px}
  </style></head><body>${pages.join('')}</body></html>`;
  const frame = document.createElement('iframe');
  frame.style.cssText = 'position:fixed;width:0;height:0;border:0;left:-10px;top:-10px';
  document.body.appendChild(frame);
  frame.contentDocument.open(); frame.contentDocument.write(doc); frame.contentDocument.close();
  setTimeout(() => {
    frame.contentWindow.focus(); frame.contentWindow.print();
    setTimeout(() => frame.remove(), 60000);
  }, 300);
}

// (old) a few sheets as separate Excel files, more as one ZIP - no longer on the page
async function exportSelected(){
  const picked = pickedSheets();
  if (!picked.length){ alert('علّم على السجلات اللي عايز تصدّرها الأول (المربع جنب كل سجل)'); return; }
  if (picked.length > ZIP_ABOVE){
    await downloadFile(`/api/periods/export_zip?ids=${picked.map(p => p.id).join(',')}`, 'سجلات.zip');
    return;
  }
  const problems = [];
  for (const p of picked){
    const r = await fetchDownload(`/api/periods/${p.id}/export`, `${p.type_name}_${p.start_date}.xlsx`);
    if (!r.ok) problems.push(`${p.type_name} (${p.start_date}): ${r.error}`);
  }
  if (problems.length) alert('متصدرش:\n' + problems.join('\n'));
}

async function deleteSelected(){
  const picked = pickedSheets();
  if (!picked.length){ alert('علّم على السجلات اللي عايز تمسحها الأول'); return; }
  const fit = picked.filter(p => p.can_delete);
  if (!fit.length){ alert('مينفعش تمسح السجلات المحددة (بعد ما اتبعتت المدير أو المشرف العام بس اللي يمسحوها، والمعتمد المدير بس)'); return; }
  const approved = fit.filter(p => p.status === 'approved').length;
  const skipped = picked.length - fit.length;
  if (!confirm(`حذف ${fit.length} سجل نهائياً؟` + (approved ? `\nمنهم ${approved} معتمد.` : '') +
               (skipped ? `\n(${skipped} من المحدد مينفعش يتمسحوا وهيفضلوا زي ما هم)` : '') +
               '\nمش هيرجعوا إلا من النسخة الاحتياطية.')) return;
  const {ok, data} = await sendJSON('/api/periods/delete', 'POST', {period_ids: fit.map(p => p.id)});
  if (ok) alert(`اتمسح ${data.deleted} سجل ✓`);
  loadTodo();
}

async function openPeriod(periodId, returnTo){
  // back to the list it was opened from (default: whatever tab is showing)
  const from = returnTo || (document.querySelector('.tab-btn.active') || {}).dataset?.tab || 'todo';
  if (!okToDiscard()) return;
  const res = await fetch(`/api/periods/${periodId}`);
  const data = await readJSON(res);
  if (!res.ok){ alert(data.error || 'حدث خطأ'); return; }
  currentPeriodId = periodId;
  currentPeriod = data.period;
  gridContext = {typeId: String(data.period.logbook_type_id), start: data.period.start_date,
                 end: data.period.end_date, title: data.period.title || '', mode: 'open'};
  currentEmployees = data.employees;
  currentDays = buildDayList(data.period.start_date, data.period.end_date);
  currentExtra = data.extra || {};

  renderTable(data.attendance);
  showSheet(from === 'entry' && sheetReturnTo ? sheetReturnTo : from);
  $('#exportBtn').classList.remove('hidden');
  setGridInfo(currentPeriod.can_edit ? '' : 'للعرض فقط');
  $('#saveStatus').textContent = '';

}

// ---------- manage ----------
$('#addTypeBtn').addEventListener('click', async () => {
  const name = $('#newTypeName').value.trim();
  const kind = $('#newTypeKind').value;
  if (!name) return;
  const {ok} = await sendJSON('/api/logbook_types', 'POST', {name, period_kind: kind, group_name: $('#newTypeGroup').value});
  if (!ok) return;
  $('#newTypeName').value = '';
  $('#newTypeGroup').value = '';
  await loadTypes();
});

$('#manageTypeSelect').addEventListener('change', loadEmployeesForManage);

async function loadEmployeesForManage(){
  const typeId = $('#manageTypeSelect').value;
  if (!typeId) return;
  const res = await fetch(`/api/logbook_types/${typeId}/employees`);
  const emps = await res.json();
  const ul = $('#employeeList');
  ul.innerHTML = '';
  emps.forEach(emp => {
    const li = document.createElement('li');
    const input = document.createElement('input');
    input.type = 'text';
    input.value = emp.name;
    const jobInput = document.createElement('input');
    jobInput.type = 'text';
    jobInput.placeholder = 'الوظيفه';
    jobInput.value = emp.job_title || '';
    const weekendBox = Object.assign(document.createElement('input'), {type: 'checkbox', checked: !!emp.works_weekends});
    const weekendLabel = document.createElement('label');
    weekendLabel.className = 'hint';
    weekendLabel.title = 'يظهر له "حضور" يوم الجمعة والسبت ومفيش خانة فاضية - أي حد وظيفته "أمن" بيتعلّم عليه لوحده';
    weekendLabel.append(weekendBox, ' بيشتغل الجمعة والسبت');
    const saveEdit = async () => {
      const {ok} = await sendJSON(`/api/employees/${emp.id}`, 'PUT',
        {name: input.value, job_title: jobInput.value, works_weekends: weekendBox.checked});
      if (!ok){
        input.value = emp.name; // revert so it doesn't look like it saved
        jobInput.value = emp.job_title || '';
        weekendBox.checked = !!emp.works_weekends;
      } else {
        loadEmployeesForManage();  // security job titles get the box ticked by the server
      }
    };
    input.addEventListener('change', saveEdit);
    jobInput.addEventListener('change', saveEdit);
    weekendBox.addEventListener('change', saveEdit);
    const delBtn = document.createElement('button');
    delBtn.textContent = 'حذف';
    delBtn.addEventListener('click', async () => {
      if (!confirm(`حذف ${emp.name}؟`)) return;
      const res = await fetch(`/api/employees/${emp.id}`, {method:'DELETE'});
      if (!res.ok){ alert((await readJSON(res)).error || 'مقدرتش أمسح الموظف'); return; }
      loadEmployeesForManage();
    });
    li.appendChild(input);
    li.appendChild(jobInput);
    li.appendChild(weekendLabel);
    li.appendChild(delBtn);
    ul.appendChild(li);
  });
}

$('#addEmployeeBtn').addEventListener('click', async () => {
  const typeId = $('#manageTypeSelect').value;
  const name = $('#newEmployeeName').value.trim();
  const jobTitle = $('#newEmployeeJobTitle').value.trim();
  if (!typeId || !name) return;
  const {ok} = await sendJSON(`/api/logbook_types/${typeId}/employees`, 'POST', {name, job_title: jobTitle});
  if (!ok) return;
  $('#newEmployeeName').value = '';
  $('#newEmployeeJobTitle').value = '';
  loadEmployeesForManage();
});

// ---------- workers summary tab ----------
async function loadWorkersTab(){
  const typesRes = await fetch('/api/logbook_types');
  const types = await typesRes.json();
  const container = $('#workersBySection');
  container.innerHTML = '';

  for (const t of types){
    const empRes = await fetch(`/api/logbook_types/${t.id}/employees`);
    const emps = await empRes.json();

    const kindLabel = t.period_kind === 'biweekly' ? 'أسبوعين' : 'شهري';

    const section = document.createElement('div');
    section.className = 'worker-section';
    const h = document.createElement('h4');
    h.textContent = `${t.name} (${kindLabel})`;
    section.appendChild(h);

    const ul = document.createElement('ul');
    ul.className = 'worker-list';
    emps.forEach(emp => {
      const li = document.createElement('li');
      li.textContent = emp.job_title ? `${emp.name} - ${emp.job_title}` : emp.name;
      li.title = 'دبل كليك لعرض الملخص';
      li.addEventListener('dblclick', () => openSummaryModal(emp.id, emp.name, t.name, kindLabel));
      ul.appendChild(li);
    });
    if (!emps.length){
      const li = document.createElement('li');
      li.className = 'hint';
      li.textContent = 'لا يوجد موظفون في هذا القسم بعد';
      ul.appendChild(li);
    }
    section.appendChild(ul);
    container.appendChild(section);
  }
}

async function openSummaryModal(empId, empName, typeName, kindLabel){
  summaryEmpId = empId;
  $('#summaryEmpName').textContent = `${empName} - ${typeName} (${kindLabel})`;
  $('#summaryJobTitle').textContent = '';
  $('#summaryStart').value = '';
  $('#summaryEnd').value = '';
  $('#summaryModal').classList.remove('hidden');
  await refreshSummary();
}

async function refreshSummary(){
  if (!summaryEmpId) return;
  const start = $('#summaryStart').value;
  const end = $('#summaryEnd').value;
  let url = `/api/employees/${summaryEmpId}/summary`;
  if (start && end) url += `?start=${start}&end=${end}`;
  const res = await fetch(url);
  const data = await res.json();
  renderSummary(data);
}

function renderSummary(data){
  $('#summaryJobTitle').textContent = data.employee && data.employee.job_title ? `الوظيفه: ${data.employee.job_title}` : '';
  renderSummaryScan(data);

  const body = $('#summaryBody');
  body.innerHTML = '';

  const countsTable = document.createElement('table');
  countsTable.className = 'simple-table';
  const statusOrder = window.STATUSES.concat(window.GUARD_STATUSES);
  let countsHtml = '<thead><tr><th>الحالة</th><th>عدد الأيام</th></tr></thead><tbody>';
  statusOrder.forEach(s => {
    const c = data.status_counts[s] || 0;
    if (c > 0) countsHtml += `<tr><td>${esc(s)}</td><td>${c}</td></tr>`;
  });
  Object.keys(data.status_counts).forEach(s => {
    if (!statusOrder.includes(s)) countsHtml += `<tr><td>${esc(s)} (قديم)</td><td>${data.status_counts[s]}</td></tr>`;
  });
  countsHtml += '</tbody>';
  countsTable.innerHTML = countsHtml;
  body.appendChild(countsTable);

  const totals = document.createElement('p');
  totals.innerHTML =
    `<b>إجمالي ساعات السهر:</b> ${data.total_sahar_hours || 0} &nbsp;&nbsp; ` +
    `<b>إجمالي الخصم:</b> ${data.total_khasm || 0} &nbsp;&nbsp; ` +
    `<b>إجمالي الحافز:</b> ${data.total_hafez || 0} &nbsp;&nbsp; ` +
    `<b>إجمالي المواصلات:</b> ${data.total_transport || 0}`;
  body.appendChild(totals);
  const rule = document.createElement('p');
  rule.className = 'hint';
  rule.textContent = 'الخصم والحافز والمواصلات بيتحسبوا في الفترة اللي السجل بينتهي فيها. ولو يوم متسجل في سجلين، بيتحسب مرة واحدة (المعتمد الأول).';
  body.appendChild(rule);

  const entriesTitle = document.createElement('h4');
  entriesTitle.textContent = 'الخصم/الحافز/المواصلات/الملاحظات لكل فترة';
  body.appendChild(entriesTitle);

  if (!data.entries.length){
    const p = document.createElement('p');
    p.className = 'hint';
    p.textContent = 'لا يوجد بيانات إضافية محفوظة لهذا الموظف في هذا النطاق.';
    body.appendChild(p);
  } else {
    const entriesTable = document.createElement('table');
    entriesTable.className = 'simple-table';
    let html = '<thead><tr><th>الفترة</th><th>خصم</th><th>حافز</th><th>مواصلات</th><th>ملاحظات</th></tr></thead><tbody>';
    data.entries.forEach(e => {
      html += `<tr><td>${esc(e.start_date)} إلى ${esc(e.end_date)}</td><td>${e.khasm || 0}</td><td>${e.hafez || 0}</td><td>${e.transport || 0}</td><td>${esc(e.notes || '')}</td></tr>`;
    });
    html += '</tbody>';
    entriesTable.innerHTML = html;
    body.appendChild(entriesTable);
  }
}

$('#summaryCloseBtn').addEventListener('click', () => {
  $('#summaryModal').classList.add('hidden');
  summaryEmpId = null;
});
$('#summaryRefreshBtn').addEventListener('click', refreshSummary);
$('#summaryAllTimeBtn').addEventListener('click', () => {
  $('#summaryStart').value = '';
  $('#summaryEnd').value = '';
  refreshSummary();
});

// ---------- fingerprint machine ----------
// Mirror of scan_check.classify() in Python - the grid needs it live, for
// edits that aren't saved yet. Keep the two in sync.
const SCAN_LABELS = {
  ok: 'مطابق للبصمة',
  partial: 'بصمة انصراف فقط (نسي بصمة الحضور)',
  no_scan: 'مكتوب حضور بدون بصمة',
  contradiction: 'مكتوب إجازة/غياب وهو بصم',
  unrecorded: 'بصم ومكتوبش حاجة',
  override: 'مؤكد يدوياً',
};
const SCAN_FLAG_CODES = ['no_scan', 'partial', 'contradiction', 'unrecorded'];
const PRESENT_STATUSES = window.SCAN_RULES.present;  // from statuses.py on the server
const NO_SCAN_NEEDED = window.SCAN_RULES.no_scan;

function classifyScan(status, scan, override, exempt, covered){
  if (exempt || !covered) return null;
  if (override != null) return 'override';
  status = status || '';
  const hasIn = !!(scan && scan.in);
  const hasAny = !!(scan && (scan.in || scan.out));
  if (PRESENT_STATUSES.includes(status)) return hasIn ? 'ok' : (hasAny ? 'partial' : 'no_scan');
  if (NO_SCAN_NEEDED.includes(status)) return null;
  if (hasAny) return status ? 'contradiction' : 'unrecorded';
  return null;
}

function scanText(scan){
  if (!scan || (!scan.in && !scan.out)) return 'لا توجد بصمة';
  return [scan.in ? 'حضور ✓' : null, scan.out ? 'انصراف ✓' : null].filter(Boolean).join(' - ');
}

let scanAsk = 0;
async function loadScanForGrid(){
  currentScan = null;
  applyScanMarks();
  if (!currentDays.length || !can('scanner')) return;
  const start = currentDays[0].iso;
  const end = currentDays[currentDays.length - 1].iso;
  const ask = ++scanAsk;
  const res = await fetch(`/api/scan_status?start=${start}&end=${end}`);
  if (!res.ok || ask !== scanAsk) return;  // another grid was opened meanwhile
  const data = await res.json();
  currentScan = {covered: new Set(data.covered), employees: data.employees};
  applyScanMarks();
}

function renderGridScanStatus(tally){
  const box = $('#scanGridStatus');
  if (!currentScan || !currentDays.length){ box.classList.add('hidden'); return; }
  const lines = [];
  let level = 'good';
  const warn = (html, lvl = 'warn') => { lines.push(html); if (lvl === 'bad' || level === 'good') level = lvl; };
  const uncovered = currentDays.map(d => d.iso).filter(d => !currentScan.covered.has(d));
  const checked = currentDays.length - uncovered.length;
  const ranges = scanRangesOf(uncovered);
  if (!checked){
    warn(`⚠ <b>مفيش بيانات بصمة لأيام الجدول ده خالص</b> (${fmtRanges(ranges)}) - مش هيتراجع على البصمة لحد ما يتحمّل ملف الماكينة اللي فيه الأيام دي.`);
  } else if (uncovered.length){
    warn(`⚠ <b>مفيش بيانات بصمة لـ ${uncovered.length} يوم</b> (متراجعوش): ${fmtRanges(ranges)}`);
  }
  const mismatches = tally.no_scan + tally.partial + tally.contradiction;
  if (checked){
    if (mismatches){
      warn(`✗ <b>${mismatches} خانة مش مطابقة للبصمة</b>: مكتوب حضور بدون بصمة ${tally.no_scan}، ` +
        `انصراف بس ${tally.partial}، تناقض ${tally.contradiction}`, 'bad');
    } else {
      lines.push(`✓ <b>كل الأيام اللي ليها بصمة مطابقة</b> (${checked} يوم).`);
    }
  }
  const unlinked = currentEmployees.filter(e => {
    const s = currentScan.employees[e.id];
    return s && !s.exempt && !s.linked;
  });
  if (unlinked.length && checked){
    warn(`⚠ <b>مش مربوطين بالماكينة</b> (كل أيامهم هتبان بدون بصمة): ${unlinked.map(e => esc(e.name)).join('، ')}`);
  }
  box.className = 'scan-banner ' + level;
  box.innerHTML = lines.length > 1 ? '<ul>' + lines.map(l => `<li>${l}</li>`).join('') + '</ul>' : lines.join('');
}

function scanRangesOf(isoDays){
  const out = [];
  isoDays.slice().sort().forEach(d => {
    const last = out[out.length - 1];
    if (last && (new Date(d) - new Date(last[1])) === 86400000) last[1] = d;
    else out.push([d, d]);
  });
  return out;
}

function applyScanMarks(){
  const anyCovered = !!(currentScan && currentScan.covered.size);
  $('#scanLegend').classList.toggle('hidden', !anyCovered);
  const tally = {no_scan: 0, partial: 0, contradiction: 0};
  $all('#attendanceTable select.status-select').forEach(sel => {
    const td = sel.parentElement;
    td.classList.remove(...Object.keys(SCAN_LABELS).map(c => 'scan-' + c));
    const oldDot = td.querySelector('.scan-dot');
    if (oldDot) oldDot.remove();
    td.title = '';
    if (!anyCovered) return;
    const emp = currentScan.employees[sel.dataset.empId];
    if (!emp) return;
    const date = sel.dataset.date;
    const scan = emp.days[date];
    const override = Object.prototype.hasOwnProperty.call(emp.overrides, date) ? emp.overrides[date] : null;
    const code = classifyScan(sel.value, scan, override, emp.exempt, currentScan.covered.has(date));
    if (!code) return;
    if (code in tally) tally[code] += 1;
    if (code === 'unrecorded') tally.contradiction += 1;
    td.classList.add('scan-' + code);
    td.title = SCAN_LABELS[code] + ' - البصمة: ' + scanText(scan) + (override != null ? ` - السبب: ${override}` : '');
    if (code !== 'ok' && can('scanner')){
      const dot = document.createElement('span');
      dot.className = 'scan-dot scan-dot-' + code;
      dot.textContent = '!';
      dot.title = td.title + ' - اضغط للتأكيد اليدوي';
      const empId = Number(sel.dataset.empId);
      const name = (currentEmployees.find(e => e.id === empId) || {}).name || '';
      dot.addEventListener('click', () => editOverride(empId, name, date, code, override, scan, loadScanForGrid));
      td.appendChild(dot);
    }
  });
  renderGridScanStatus(tally);
}

$('#attendanceTable').addEventListener('change', e => {
  if (e.target.classList.contains('status-select')) applyScanMarks();
});

// Shared by the grid and the review tab: confirm a flagged day manually
// (e.g. attended but forgot to scan), or remove an existing confirmation.
async function editOverride(empId, name, date, code, existingReason, scan, afterChange){
  if (code === 'override'){
    if (!confirm(`${name} - ${date}\nمؤكد يدوياً: ${existingReason || ''}\n\nإلغاء التأكيد اليدوي؟`)) return;
    const {ok} = await sendJSON('/api/scan_overrides', 'DELETE', {employee_id: empId, date});
    if (ok) await afterChange();
    return;
  }
  const reason = prompt(
    `${name} - ${date}\n${SCAN_LABELS[code]} (البصمة: ${scanText(scan)})\n\n` +
    'لو المكتوب صحيح فعلاً، اكتب السبب للتأكيد اليدوي - أو اضغط إلغاء وعدّل الحالة نفسها.',
    code === 'no_scan' || code === 'partial' ? 'حضر ونسي البصمة' : ''
  );
  if (reason === null) return;
  const {ok} = await sendJSON('/api/scan_overrides', 'POST', {employee_id: empId, date, reason});
  if (ok) await afterChange();
}

function fillScanTypeSelect(){
  const sel = $('#scanReviewType');
  const current = sel.value;
  sel.innerHTML = '<option value="">كل الأقسام</option>';
  logbookTypes.forEach(t => {
    const opt = document.createElement('option');
    opt.value = t.id;
    opt.textContent = t.name;
    sel.appendChild(opt);
  });
  sel.value = current;
}

// Imported machine files, each with "حذف" (admin / fingerprint + all sections).
async function loadScanImports(){
  const table = $('#scanImportsTable');
  if (!table) return;
  const res = await fetch('/api/scanner/imports');
  if (!res.ok){ table.innerHTML = ''; return; }
  const rows = await res.json();
  if (!rows.length){ table.innerHTML = '<tr><td class="hint">لسه مفيش ملفات بصمة متسجلة.</td></tr>'; return; }
  table.innerHTML = '<thead><tr><th>الملف</th><th>من</th><th>إلى</th><th>اتسجل في</th><th>البصمات</th><th></th></tr></thead>';
  const tbody = document.createElement('tbody');
  rows.forEach(r => {
    const tr = document.createElement('tr');
    const overlap = r.days_alone < r.days ? ` <span class="hint">(${r.days - r.days_alone} يوم مشترك مع ملف تاني)</span>` : '';
    tr.innerHTML = `<td>${esc(r.source_name || '')}</td><td>${esc(r.start_date)}</td><td>${esc(r.end_date)}</td>` +
      `<td class="hint">${esc(r.imported_at || '')}</td><td>${r.scans_alone}${overlap}</td><td></td>`;
    if (can('scanner_import')){
      const del = Object.assign(document.createElement('button'), {textContent: 'حذف', className: 'danger'});
      del.addEventListener('click', async () => {
        if (!confirm(`حذف ملف البصمة "${r.source_name || ''}" (${r.start_date} إلى ${r.end_date}) نهائياً؟\n` +
                     `هيتمسح ${r.scans_alone} بصمة` + (r.days_alone < r.days ? ` (الأيام المشتركة مع ملف تاني بتفضل)` : '') +
                     '.\nربط الأسماء والتأكيدات اليدوية مش هيتمسحوا.')) return;
        const res2 = await fetch(`/api/scanner/imports/${r.id}`, {method: 'DELETE'});
        const d = await readJSON(res2);
        if (!res2.ok){ alert(d.error || 'مقدرتش أمسح الملف'); return; }
        $('#scanImportStatus').textContent = `اتمسح الملف ✓ - ${d.scans_removed} بصمة`;
        loadScanImports();
        if ($('#scanReviewBody').innerHTML) loadScanReview();
      });
      tr.lastElementChild.appendChild(del);
    }
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
}

function initScanTab(){
  loadScanImports();
  fillScanTypeSelect();
  if (can('manage')){  // the device's setup is مدير only
    loadDeviceStatus();
    loadDeviceSettings();
    loadDeviceUnlinked();
  }
  fillFpReportType();
  fillFpPicker();
  if (!$('#busStart').value) setQuickRange('bus', 'week');
  if (!$('#fpReportStart').value) setQuickRange('fpReport', 'today');
  if (!$('#scanReviewStart').value){
    const now = new Date();
    $('#scanReviewStart').value = isoOf(new Date(now.getFullYear(), now.getMonth(), 1));
    $('#scanReviewEnd').value = isoOf(now);
  }
}

$('#scanPreviewBtn').addEventListener('click', async () => {
  const input = $('#scanFile');
  if (!input.files.length){ $('#scanImportStatus').textContent = 'اختر ملف الماكينة أولاً'; return; }
  scanPendingFile = input.files[0];
  const fd = new FormData();
  fd.append('file', scanPendingFile);
  $('#scanImportStatus').textContent = 'جارٍ قراءة الملف...';
  const res = await fetch('/api/scanner/preview', {method: 'POST', body: fd});
  const data = await readJSON(res);
  if (!res.ok){
    $('#scanImportStatus').textContent = `خطأ: ${data.error || 'فشلت قراءة الملف'}`;
    $('#scanMatchWrap').classList.add('hidden');
    return;
  }
  $('#scanImportStatus').textContent = '';
  renderScanMatch(data);
});

function renderScanMatch(data){
  const confText = {saved: '✓ محفوظ من قبل', exact: '✓ مطابق', likely: '؟ متشابه - راجعه', none: '✗ مش موجود - اختار أو تجاهل'};
  const needReview = data.names.filter(n => n.confidence === 'likely' || n.confidence === 'none').length;
  $('#scanMatchInfo').innerHTML =
    `الملف فيه <b>${data.total_events}</b> حركة بصمة لـ <b>${data.names.length}</b> اسم، من ${esc(data.start_date)} إلى ${esc(data.end_date)}. ` +
    (needReview ? `<b>${needReview}</b> اسم محتاج مراجعة (باللون الأصفر/الأحمر).` : 'كل الأسماء اتربطت.');

  const groups = {};
  data.employees.forEach(e => { (groups[e.type_name] = groups[e.type_name] || []).push(e); });
  const optionsHtml = '<option value="">— تجاهل (مش موظف عندنا) —</option>' +
    Object.keys(groups).map(g => `<optgroup label="${esc(g)}">` +
      groups[g].map(e => `<option value="${e.id}">${esc(e.name)}</option>`).join('') + '</optgroup>').join('');

  const table = $('#scanMatchTable');
  table.innerHTML = '<thead><tr><th>الاسم في الماكينة</th><th>أيام بصمة</th><th>أيام انصراف بس</th><th>الموظف في البرنامج</th><th>الحالة</th></tr></thead>';
  const tbody = document.createElement('tbody');
  const order = {none: 0, likely: 1, exact: 2, saved: 3};
  [...data.names].sort((a, b) => order[a.confidence] - order[b.confidence]).forEach(n => {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td>${esc(n.scanner_name)}</td><td>${n.days}</td><td>${n.out_only_days || ''}</td><td></td>` +
      `<td class="conf-${n.confidence}">${confText[n.confidence]}</td>`;
    const sel = document.createElement('select');
    sel.className = 'scan-map-select';
    sel.dataset.scannerName = n.scanner_name;
    sel.innerHTML = optionsHtml;
    sel.value = n.employee_id || '';
    tr.children[3].appendChild(sel);
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);

  const uw = $('#scanUnscannedWrap');
  uw.innerHTML = '';
  if (data.unscanned_employees.length){
    const box = document.createElement('div');
    box.innerHTML = '<h4>موظفين في البرنامج مالهمش أي بصمة في الملف</h4>' +
      '<p class="hint">لو الموظف مش مسجل على الماكينة أصلاً (زي الأمن أو شغل خارجي)، علّم عليه عشان ميظهرش كله أحمر في المراجعة.</p>';
    data.unscanned_employees.forEach(e => {
      const label = document.createElement('label');
      label.style.display = 'block';
      label.innerHTML = `<input type="checkbox" class="scan-exempt-check" value="${e.id}" ${e.scanner_exempt ? 'checked' : ''}> ` +
        `${esc(e.name)} <span class="hint">(${esc(e.type_name)})</span> - مش على الماكينة`;
      box.appendChild(label);
    });
    uw.appendChild(box);
  }
  $('#scanMatchWrap').classList.remove('hidden');
}

$('#scanSaveBtn').addEventListener('click', async () => {
  if (!scanPendingFile) return;
  const mapping = {};
  const usedBy = {};
  $all('.scan-map-select').forEach(sel => {
    const id = sel.value ? Number(sel.value) : null;
    mapping[sel.dataset.scannerName] = id;
    if (id) (usedBy[id] = usedBy[id] || []).push(sel.dataset.scannerName);
  });
  const dups = Object.values(usedBy).filter(names => names.length > 1);
  if (dups.length && !confirm('في أكتر من اسم في الماكينة مربوطين بنفس الموظف:\n' +
      dups.map(d => d.join(' / ')).join('\n') + '\n\nتكمل الحفظ؟')) return;

  const fd = new FormData();
  fd.append('file', scanPendingFile);
  fd.append('mapping', JSON.stringify(mapping));
  fd.append('exempt', JSON.stringify($all('.scan-exempt-check').filter(c => c.checked).map(c => Number(c.value))));
  const res = await fetch('/api/scanner/save', {method: 'POST', body: fd});
  const data = await res.json();
  if (!res.ok){ alert(data.error || 'حدث خطأ أثناء الحفظ'); return; }
  $('#scanImportStatus').textContent =
    `تم الحفظ ✓ - ${data.inserted} حركة جديدة` + (data.already_saved ? `، ${data.already_saved} كانت محفوظة قبل كده` : '') +
    (data.ignored_names.length ? `، اتجاهل: ${data.ignored_names.join('، ')}` : '');
  $('#scanMatchWrap').classList.add('hidden');
  $('#scanFile').value = '';
  scanPendingFile = null;
  $('#scanReviewStart').value = data.start_date;
  $('#scanReviewEnd').value = data.end_date;
  loadScanImports();
  await loadScanReview();
});

$('#scanReviewBtn').addEventListener('click', loadScanReview);
$('#scanReviewFilter').addEventListener('change', loadScanReview);

async function loadScanReview(){
  const start = $('#scanReviewStart').value;
  const end = $('#scanReviewEnd').value;
  if (!start || !end){ alert('اختر تاريخ البداية والنهاية'); return; }
  const typeId = $('#scanReviewType').value;
  const params = new URLSearchParams({start, end});
  if (typeId) params.set('logbook_type_id', typeId);
  if ($('#scanReviewFilter').value === 'all') params.set('all', '1');
  const res = await fetch(`/api/scan_review?${params}`);
  const data = await res.json();
  if (!res.ok){ alert(data.error || 'حدث خطأ'); return; }
  renderScanReview(data);
}

function fmtRanges(ranges){
  const f = iso => fmtDMY(new Date(iso + 'T00:00:00'));
  return ranges.map(([a, b]) => a === b ? f(a) : `من ${f(a)} إلى ${f(b)}`).join('، ');
}
function dayCount(ranges){
  return ranges.reduce((n, [a, b]) => n + Math.round((new Date(b) - new Date(a)) / 86400000) + 1, 0);
}

// Always says what was actually compared - a day is only judged when it's in
// a saved sheet AND in a machine file, so "no problems" must never be shown
// when nothing (or only part of the sheet) could be checked.
function renderScanBanner(data){
  const box = $('#scanReviewBanner');
  box.innerHTML = '';
  const lines = [];
  let level = 'good';
  const warn = (html, lvl = 'warn') => { lines.push(html); if (lvl === 'bad' || level === 'good') level = lvl; };

  const t = {no_scan: 0, partial: 0, contradiction: 0};
  data.employees.forEach(e => {
    t.no_scan += e.counts.no_scan; t.partial += e.counts.partial;
    t.contradiction += e.counts.contradiction + e.counts.unrecorded;
  });
  const mismatches = t.no_scan + t.partial + t.contradiction;
  const unlinked = data.employees.filter(e => !e.exempt && !e.linked);

  if (!data.sheet_days){
    warn('⚠ <b>مفيش سجل حضور محفوظ</b> في الفترة دي للقسم ده - مفيش حاجة تتقارن بالبصمة.');
  } else if (!data.checked_days){
    warn('⚠ <b>مفيش ولا يوم اتراجع:</b> تواريخ سجل الحضور المحفوظ مش موجودة في أي ملف بصمة محمّل.', 'bad');
  }
  if (data.no_scan_data_ranges.length && data.checked_days){
    warn(`⚠ <b>مفيش بيانات بصمة لـ ${dayCount(data.no_scan_data_ranges)} يوم</b> من أيام السجل (متراجعوش): ${fmtRanges(data.no_scan_data_ranges)}`);
  } else if (data.no_scan_data_ranges.length){
    lines.push(`أيام السجل اللي ملهاش بصمة: ${fmtRanges(data.no_scan_data_ranges)}`);
  }
  if (data.no_sheet_ranges.length){
    warn(`⚠ <b>في بصمات لأيام مفيش لها سجل حضور محفوظ:</b> ${fmtRanges(data.no_sheet_ranges)}`);
  }
  if (data.checked_days){
    if (mismatches){
      warn(`✗ <b>في ${mismatches} حالة مش مطابقة بين السجل والبصمة</b> (في ${data.checked_days} يوم اتراجعوا): ` +
        `مكتوب حضور بدون بصمة ${t.no_scan}، انصراف بس ${t.partial}، تناقض ${t.contradiction}`, 'bad');
    } else {
      lines.push(`✓ <b>كل الأيام اللي اتراجعت مطابقة للبصمة</b> (${data.checked_days} يوم).`);
    }
  }
  if (unlinked.length){
    warn(`⚠ <b>${unlinked.length} موظف مش مربوط بأي اسم في الماكينة</b> (كل أيامه هتبان بدون بصمة): ` +
      unlinked.map(e => esc(e.name)).join('، ') +
      ' - اربطه عند استيراد ملف الماكينة، أو علّم عليه "مش على الماكينة".');
  }
  if (!data.covered_days && data.sheet_days){
    lines.push('حمّل ملف ماكينة البصمة اللي فيه الأيام دي من أعلى الصفحة.');
  }

  const div = document.createElement('div');
  div.className = 'scan-banner ' + level;
  div.innerHTML = lines.length > 1 ? '<ul>' + lines.map(l => `<li>${l}</li>`).join('') + '</ul>' : lines.join('');
  box.appendChild(div);
}

function renderScanReview(data){
  const filter = $('#scanReviewFilter').value;
  const body = $('#scanReviewBody');
  body.innerHTML = '';
  renderScanBanner(data);
  const last = data.scan_imports[0];
  $('#scanReviewInfo').textContent = last
    ? `آخر ملف بصمة اتحمّل: من ${last.start_date} إلى ${last.end_date}.`
    : 'لسه متحمّلش أي ملف بصمة.';

  const clean = [];
  const exempt = [];
  data.employees.forEach(emp => {
    if (emp.exempt){ exempt.push(emp); return; }
    const matches = code => filter ? code === filter : code !== 'override';
    const days = filter === 'all' ? emp.days : emp.days.filter(d => filter === 'contradiction'
      ? (d.code === 'contradiction' || d.code === 'unrecorded') : matches(d.code));
    if (!days.length){ if (!filter) clean.push(emp); return; }
    body.appendChild(renderScanWorker(emp, days));
  });

  if (clean.length && data.checked_days){
    const p = document.createElement('p');
    p.className = 'hint';
    p.append(`بدون مخالفات (${clean.length}): `);
    clean.forEach((e, i) => {
      const a = Object.assign(document.createElement('span'), {className: 'fp-name-link', textContent: e.name,
                                                               title: 'البصمة يوم بيوم'});
      a.addEventListener('click', () => openFpPerson(e.id, e.name, $('#scanReviewStart').value, $('#scanReviewEnd').value));
      p.append(a, i < clean.length - 1 ? '، ' : '');
    });
    body.appendChild(p);
  }
  if (exempt.length){
    const box = document.createElement('div');
    box.className = 'hint';
    box.textContent = 'مستثنى من البصمة: ';
    if (!can('scanner')) box.textContent += exempt.map(e => e.name).join('، ');
    exempt.filter(() => can('scanner')).forEach(e => {
      const b = document.createElement('button');
      b.textContent = `${e.name} (إلغاء الاستثناء)`;
      b.addEventListener('click', async () => {
        const {ok} = await sendJSON(`/api/employees/${e.id}/scanner_exempt`, 'PUT', {exempt: false});
        if (ok) loadScanReview();
      });
      box.appendChild(b);
    });
    body.appendChild(box);
  }
}

function renderScanWorker(emp, days){
  const wrap = document.createElement('div');
  wrap.className = 'scan-worker';
  const c = emp.counts;
  const head = document.createElement('div');
  head.className = 'scan-worker-head';
  head.title = 'دبل كليك: البصمة يوم بيوم';
  head.addEventListener('dblclick', e => {
    if (e.target.closest('button')) return;
    openFpPerson(emp.id, emp.name, $('#scanReviewStart').value, $('#scanReviewEnd').value);
  });
  head.innerHTML = `<b>${esc(emp.name)}</b><span class="hint">${esc(emp.type_name)}</span>` +
    (c.no_scan ? `<span class="scan-chip scan-no_scan">بدون بصمة: ${c.no_scan}</span>` : '') +
    (c.partial ? `<span class="scan-chip scan-partial">انصراف بس: ${c.partial}</span>` : '') +
    (c.contradiction + c.unrecorded ? `<span class="scan-chip scan-contradiction">تناقض: ${c.contradiction + c.unrecorded}</span>` : '') +
    (c.override ? `<span class="scan-chip scan-override">مؤكد يدوياً: ${c.override}</span>` : '') +
    `<span class="scan-chip scan-ok">مطابق: ${c.ok}</span>`;
  if (can('scanner')){
    const exemptBtn = document.createElement('button');
    exemptBtn.textContent = 'مش على الماكينة (استثناء)';
    exemptBtn.addEventListener('click', async () => {
      if (!confirm(`استثناء ${emp.name} من مراجعة البصمة بالكامل؟`)) return;
      const {ok} = await sendJSON(`/api/employees/${emp.id}/scanner_exempt`, 'PUT', {exempt: true});
      if (ok) loadScanReview();
    });
    head.appendChild(exemptBtn);
  }
  wrap.appendChild(head);

  const table = document.createElement('table');
  table.className = 'simple-table';
  table.innerHTML = '<thead><tr><th>التاريخ</th><th>اليوم</th><th>حضور</th><th>انصراف</th><th>المكتوب</th><th>النتيجة</th><th></th></tr></thead>';
  const tbody = document.createElement('tbody');
  const plain = new Set(['off', 'no_data', 'no_sheet']);
  days.forEach(d => {
    const tr = document.createElement('tr');
    tr.className = 'rv-' + d.code;
    const dt = new Date(d.date + 'T00:00:00');
    const scan = {in: d.scan_in, out: d.scan_out};
    const result = plain.has(d.code) ? `<span class="hint">${esc(d.label)}</span>`
      : `<span class="scan-chip scan-${d.code === 'off_day' ? 'contradiction' : d.code}">${esc(d.label)}</span>`;
    tr.innerHTML = `<td>${fmtDMY(dt)}</td><td>${ARABIC_DAYS_JS[dt.getDay()]}</td>` +
      `<td class="rv-time">${esc(d.in || '')}</td><td class="rv-time">${esc(d.out || '')}</td><td>${esc(d.status || '—')}</td>` +
      `<td>${result}` + (d.late_min ? ` <span class="scan-chip scan-partial">متأخر ${d.late_min} د</span>` : '') +
      (d.override_reason ? ` <span class="hint">(${esc(d.override_reason)}${d.override_by ? ' - ' + esc(d.override_by) : ''})</span>` : '') +
      '</td><td></td>';
    if (can('scanner') && !plain.has(d.code) && d.code !== 'ok' && d.code !== 'off_day'){
      const btn = document.createElement('button');
      btn.textContent = d.code === 'override' ? 'إلغاء التأكيد' : 'تأكيد يدوي';
      btn.addEventListener('click', () => editOverride(emp.id, emp.name, d.date, d.code, d.override_reason, scan, loadScanReview));
      tr.lastChild.appendChild(btn);
    }
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
  return wrap;
}

function renderSummaryScan(data){
  const box = $('#summaryScan');
  box.innerHTML = '';
  const emp = data.employee || {};
  const toggle = document.createElement('button');
  toggle.textContent = emp.scanner_exempt ? 'مستثنى من البصمة - إلغاء الاستثناء' : 'استثناء من مراجعة البصمة';
  toggle.addEventListener('click', async () => {
    const {ok} = await sendJSON(`/api/employees/${emp.id}/scanner_exempt`, 'PUT', {exempt: !emp.scanner_exempt});
    if (ok) refreshSummary();
  });
  const c = data.scan_counts;
  if (!emp.scanner_exempt && c && Object.values(c).some(v => v)){
    box.innerHTML = '<b>البصمة:</b>' +
      `<span class="scan-chip scan-ok">مطابق: ${c.ok}</span>` +
      `<span class="scan-chip scan-no_scan">مكتوب حضور بدون بصمة: ${c.no_scan}</span>` +
      `<span class="scan-chip scan-partial">انصراف بس: ${c.partial}</span>` +
      `<span class="scan-chip scan-contradiction">تناقض: ${c.contradiction + c.unrecorded}</span>` +
      `<span class="scan-chip scan-override">مؤكد يدوياً: ${c.override}</span>`;
  } else if (emp.scanner_exempt){
    box.innerHTML = '<span class="hint">مستثنى من مراجعة البصمة</span>';
  }
  if (can('scanner')) box.appendChild(toggle);
}

// ---------- forms: export for one or many sections, import many files ----------
// A checkbox per section (keeps what was ticked when redrawn). Used by the
// bulk forms and the payroll report.
// Sections in a group (المهندسين...) are listed under the group's name, and
// ticking the group ticks all its sections. Each section keeps its own sheet.
function renderSectionPicks(box, cls){
  const kept = new Set($all(`.${cls}:checked`).map(c => Number(c.value)));
  box.innerHTML = '';
  let items = null, current = null;
  logbookTypes.forEach(t => {
    const l = document.createElement('label');
    const kind = t.period_kind === 'biweekly' ? 'أسبوعين' : 'شهري';
    l.innerHTML = `<input type="checkbox" class="${cls}" value="${t.id}" data-kind="${t.period_kind}" ${kept.has(t.id) ? 'checked' : ''}> ` +
      `${esc(t.name)} <span class="kind">(${kind})</span>`;
    const group = t.group_name || '';
    if (!group){ box.appendChild(l); return; }
    if (group !== current){
      current = group;
      const wrap = document.createElement('div');
      wrap.className = 'sec-group';
      wrap.innerHTML = `<label class="sec-group-head"><input type="checkbox" class="sec-group-pick"> ${esc(group)} <span class="kind"></span></label>`;
      items = document.createElement('div');
      items.className = 'sec-group-items';
      wrap.appendChild(items);
      box.appendChild(wrap);
    }
    items.appendChild(l);
  });
  box.querySelectorAll('.sec-group').forEach(wrap => {
    const secs = [...wrap.querySelectorAll(`.${cls}`)];
    wrap.querySelector('.sec-group-head .kind').textContent = `(${secs.length})`;
    // runs before the box's own change listener, so the counts see the new ticks
    wrap.querySelector('.sec-group-pick').addEventListener('change', e => { secs.forEach(c => { c.checked = e.target.checked; }); });
  });
  syncGroupPicks(box, cls);
}

// A group's box: ticked when all its sections are, a dash when only some are.
function syncGroupPicks(box, cls){
  box.querySelectorAll('.sec-group').forEach(wrap => {
    const secs = [...wrap.querySelectorAll(`.${cls}`)];
    const n = secs.filter(c => c.checked).length;
    const pick = wrap.querySelector('.sec-group-pick');
    pick.checked = n > 0 && n === secs.length;
    pick.indeterminate = n > 0 && n < secs.length;
  });
}

function pickSections(cls, filter){
  $all(`.${cls}`).forEach(c => { c.checked = filter(c.dataset.kind); });
}

function renderBulkSections(){
  renderSectionPicks($('#bulkSections'), 'bulk-sec');
  // someone with a single section (usually a worker) has it ticked already
  if (logbookTypes.length === 1) $all('.bulk-sec').forEach(c => { c.checked = true; });
  updateBulkDates();
}

function bulkSelected(){ return $all('.bulk-sec:checked'); }

function updateBulkDates(){
  const sel = bulkSelected();
  const hasBi = sel.some(c => c.dataset.kind === 'biweekly');
  const hasMo = sel.some(c => c.dataset.kind === 'monthly');
  $('#bulkBiStartWrap').classList.toggle('hidden', !hasBi);
  $('#bulkMoStartWrap').classList.toggle('hidden', !hasMo);
  $('#bulkPickCount').textContent = sel.length
    ? `${sel.length} قسم متحدد` + (hasBi && hasMo ? ' (أسبوعين + شهري)' : '')
    : 'مفيش أقسام متحددة';
  setDropSummary('#bulkSectionsSummary', sel);
  syncGroupPicks($('#bulkSections'), 'bulk-sec');
}

// A sections dropdown's button names what's ticked (a count when it's many).
function setDropSummary(summarySel, ticked){
  const ids = new Set(ticked.map(c => Number(c.value)));
  const picked = logbookTypes.filter(t => ids.has(t.id));
  // a group with all its sections ticked is named once (e.g. "المهندسين")
  const names = [], done = new Set();
  picked.forEach(t => {
    const g = t.group_name;
    if (g && logbookTypes.filter(x => x.group_name === g).every(x => ids.has(x.id))){
      if (!done.has(g)){ done.add(g); names.push(g); }
    } else names.push(t.name);
  });
  $(summarySel).textContent = 'الأقسام: ' + (!picked.length ? 'اختار'
    : picked.length === logbookTypes.length && picked.length > 1 ? `الكل (${picked.length})`
    : names.length <= 3 ? names.join('، ') : `${picked.length} قسم`) + ' ▾';
}

// close a sections dropdown when clicking anywhere else
document.addEventListener('click', e => {
  $all('.sec-dropdown[open]').forEach(drop => { if (!drop.contains(e.target)) drop.open = false; });
});

function bulkPick(filter){
  pickSections('bulk-sec', filter);
  updateBulkDates();
}
$('#bulkSections').addEventListener('change', updateBulkDates);
// The two pay periods of a month, as the مشرف set them (فترات الشهور): first =
// 2-week sections' 1st period; second = every section, 2-week from the 2nd
// period's start and monthly from the 1st period's start, to the 2nd's end.
// A month nobody set yet: 1-14 / 15-end (the worker can't use that - null).
const IS_WORKER = window.ME.role === 'worker';
let MONTH_PERIODS = {}, monthPeriodsLoaded = false;
async function loadMonthPeriods(){
  const res = await fetch('/api/month_periods');
  if (res.ok){ MONTH_PERIODS = Object.fromEntries((await res.json()).map(m => [m.month, m])); monthPeriodsLoaded = true; }
  renderMonthPeriods();
}
function periodDates(monthValue, which){
  const set = MONTH_PERIODS[monthValue];
  if (set) return which === 'first'
    ? {bi: set.p1_start, mo: '', end: set.p1_end}
    : {bi: set.p2_start, mo: set.p1_start, end: set.p2_end};
  if (IS_WORKER){ alert('الشهر ده لسه ملوش فترات - اطلب من المشرف العام أو المدير يحددها'); return null; }
  const [y, m] = monthValue.split('-').map(Number);
  const iso = d => isoOf(new Date(y, m - 1, d));
  const last = new Date(y, m, 0).getDate();
  return which === 'first'
    ? {bi: iso(1), mo: '', end: iso(14)}
    : {bi: iso(15), mo: iso(1), end: iso(last)};
}
// One range for the single-range screens: first / second / the whole month.
function monthRange(monthValue, which){
  const set = MONTH_PERIODS[monthValue];
  if (!set){ alert('الشهر ده لسه ملوش فترات - المشرف العام أو المدير يحددها من "فترات الشهور" في تبويب التسجيل والنماذج'); return null; }
  return which === 'first' ? [set.p1_start, set.p1_end] : which === 'second' ? [set.p2_start, set.p2_end] : [set.p1_start, set.p2_end];
}
function thisMonth(){ const n = new Date(); return `${n.getFullYear()}-${pad(n.getMonth() + 1)}`; }

function bulkPeriod(which){
  if (!$('#bulkMonth').value) $('#bulkMonth').value = thisMonth();
  const d = periodDates($('#bulkMonth').value, which);
  if (!d) return;
  bulkPick(which === 'first' ? (k => k === 'biweekly') : (() => true));
  $('#bulkBiStart').value = d.bi;
  $('#bulkMoStart').value = d.mo;
  $('#bulkEnd').value = d.end;
  endChangedByHand = false;
  bulkPeriodPicked = which;
}
let bulkPeriodPicked = null;
$('#bulkMonth').value = thisMonth();
$('#bulkMonth').addEventListener('change', () => { if (bulkPeriodPicked) bulkPeriod(bulkPeriodPicked); });
$('#bulkPickFirst').addEventListener('click', () => bulkPeriod('first'));
$('#bulkPickSecond').addEventListener('click', () => bulkPeriod('second'));
$('#bulkPickNone').addEventListener('click', () => { bulkPeriodPicked = null; bulkPick(() => false); });

// The end date is worked out from the start dates (a month for monthly
// sections, 14 days for 2-week ones) until it's changed by hand.
let endChangedByHand = false;
function suggestEnd(){
  if (endChangedByHand) return;
  const sel = bulkSelected();
  const mo = sel.some(c => c.dataset.kind === 'monthly') && $('#bulkMoStart').value;
  const bi = sel.some(c => c.dataset.kind === 'biweekly') && $('#bulkBiStart').value;
  if (mo) $('#bulkEnd').value = monthlyEnd($('#bulkMoStart').value);
  else if (bi) $('#bulkEnd').value = addDays($('#bulkBiStart').value, 13);
}
$('#bulkBiStart').addEventListener('change', suggestEnd);
$('#bulkMoStart').addEventListener('change', suggestEnd);
$('#bulkSections').addEventListener('change', suggestEnd);
$('#bulkEnd').addEventListener('change', () => { endChangedByHand = !!$('#bulkEnd').value; });

// Downloads through fetch so a server error shows as a message instead of
// navigating the page away to raw JSON.
async function downloadFile(url, fallbackName){
  const res = await fetch(url);
  if (!res.ok){
    let msg = 'حدث خطأ أثناء تجهيز الملف';
    try { msg = (await res.json()).error || msg; } catch (e) { /* not JSON */ }
    alert(msg);
    return false;
  }
  const blob = await res.blob();
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = filenameFromDisposition(res.headers.get('Content-Disposition')) || fallbackName;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  return true;
}

const ZIP_ABOVE = 5;  // more sections than this come as one ZIP instead of separate files

$('#bulkExportBtn').addEventListener('click', async () => {
  const sel = bulkSelected();
  if (!sel.length){ alert('اختر قسم واحد على الأقل'); return; }
  const end = $('#bulkEnd').value, title = $('#bulkTitle').value.trim();
  const startOf = c => c.dataset.kind === 'biweekly' ? $('#bulkBiStart').value : $('#bulkMoStart').value;
  if (sel.some(c => !startOf(c)) || !end){ alert('اختر تاريخ البداية والنهاية أولاً'); return; }

  if (sel.length > ZIP_ABOVE){
    const params = new URLSearchParams({section_ids: sel.map(c => c.value).join(','), end, title});
    if (!$('#bulkBiStartWrap').classList.contains('hidden')) params.set('biweekly_start', $('#bulkBiStart').value);
    if (!$('#bulkMoStartWrap').classList.contains('hidden')) params.set('monthly_start', $('#bulkMoStart').value);
    $('#bulkExportStatus').textContent = 'جارٍ تجهيز النماذج...';
    const ok = await downloadFile(`/api/bulk_template?${params}`, 'نماذج.zip');
    $('#bulkExportStatus').textContent = ok ? `تم ✓ - ${sel.length} قسم في ملف مضغوط واحد: فك الضغط ووزّع النماذج` : '';
    return;
  }
  // one Excel file per section, straight into Downloads (the browser may ask
  // once to allow this site to download several files - press Allow)
  let done = 0;
  const problems = [];
  for (const c of sel){
    const name = logbookTypes.find(t => String(t.id) === c.value).name;
    $('#bulkExportStatus').textContent = `جارٍ تنزيل ${name}...`;
    const params = new URLSearchParams({logbook_type_id: c.value, start_date: startOf(c), end_date: end, title});
    const r = await fetchDownload(`/api/template?${params}`, `نموذج_${name}.xlsx`);
    if (r.ok) done++; else problems.push(`${name}: ${r.error}`);
  }
  $('#bulkExportStatus').textContent = (done ? `تم تنزيل ${done} ملف ✓ (في فولدر التنزيلات)` : '') +
    (problems.length ? ` - متنزلش: ${problems.join('، ')}` : '');
});

// Like downloadFile, but reports the problem instead of a popup (several in a row).
async function fetchDownload(url, fallbackName){
  const res = await fetch(url);
  if (!res.ok) return {ok: false, error: (await readJSON(res)).error || 'حدث خطأ'};
  const blob = await res.blob();
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = filenameFromDisposition(res.headers.get('Content-Disposition')) || fallbackName;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  await new Promise(r => setTimeout(r, 400));  // browsers drop downloads started too close together
  return {ok: true};
}

// Choosing files reads them straight away (no separate "read" button).
$('#bulkImportFiles').addEventListener('change', previewImport);

function bulkFormData(){
  const fd = new FormData();
  Array.from($('#bulkImportFiles').files).forEach(f => fd.append('files', f));
  return fd;
}

let previewAsk = 0;
async function previewImport(){
  $('#bulkSaveBtn').classList.add('hidden');  // only files that were read can be saved
  $('#bulkPreviewTable').innerHTML = '';
  $('#bulkSaveStatus').textContent = '';
  if (!$('#bulkImportFiles').files.length){ $('#bulkImportStatus').textContent = ''; return; }
  const ask = ++previewAsk;
  $('#bulkImportStatus').textContent = 'جارٍ قراءة الملفات...';
  const res = await fetch('/api/bulk_import/preview', {method: 'POST', body: bulkFormData()});
  const data = await readJSON(res);
  if (ask !== previewAsk) return;  // other files were chosen meanwhile
  if (!res.ok){ $('#bulkImportStatus').textContent = data.error || 'حدث خطأ'; return; }
  renderBulkPreview(data.files);
}

function renderBulkPreview(files){
  const ok = files.filter(f => f.ok);
  const updates = ok.filter(f => f.updates_existing).length;
  $('#bulkImportStatus').innerHTML = `${files.length} ملف: <b>${ok.length} جاهز للحفظ</b>` +
    (updates ? `، منهم ${updates} هيحدّث سجل محفوظ قبل كده` : '') +
    (files.length - ok.length ? `، <b>${files.length - ok.length} فيه مشكلة ومش هيتحفظ</b>` : '');
  const table = $('#bulkPreviewTable');
  const choosing = files.some(f => f.ok && !f.saved);
  const allTicked = !files.some(f => f.not_selected);
  table.innerHTML = `<thead><tr><th>${choosing ? `<input type="checkbox" id="bulkPickAllFiles" ${allTicked ? 'checked' : ''} title="الكل">` : ''}</th>` +
    '<th>الملف</th><th>القسم</th><th>الفترة</th><th>الموظفين</th><th>الأيام المعبأة</th><th>الحالة</th></tr></thead>';
  const tbody = document.createElement('tbody');
  files.forEach((f, i) => {
    const tr = document.createElement('tr');
    if (!f.ok) tr.className = 'bulk-bad';
    else if (f.updates_existing && !f.saved) tr.className = 'bulk-update';
    let status = !f.ok ? `✗ ${esc(f.error)}`
      : f.saved ? (f.updates_existing ? '✓ اتحفظ (تحديث)' : '✓ اتحفظ')
      : f.updates_existing ? '⚠ هيحدّث سجل محفوظ قبل كده' : '✓ جديد';
    if (f.ok && f.skipped && f.skipped.length) status += `<div class="hint">اتشالوا من البرنامج ومش هيتحفظوا: ${esc(f.skipped.join('، '))}</div>`;
    if (f.ok && f.missing && f.missing.length) status += `<div class="hint">اتضافوا بعد النموذج ومش في الملف: ${esc(f.missing.join('، '))}</div>`;
    if (f.not_selected) status = 'متحفظش (مكانش متعلّم عليه)';
    const pick = f.ok && !f.saved
      ? `<input type="checkbox" class="bulk-file-pick" value="${i}" data-update="${f.updates_existing ? 1 : 0}" ${f.not_selected ? '' : 'checked'}>` : '';
    tr.innerHTML = `<td>${pick}</td><td>${esc(f.file)}</td><td>${esc(f.section || '')}</td>` +
      `<td>${f.ok ? esc(f.start_date) + ' إلى ' + esc(f.end_date) + (f.title ? ' - ' + esc(f.title) : '') : ''}</td>` +
      `<td>${f.ok ? f.employees : ''}</td><td>${f.ok ? `${f.filled_days} من ${f.total_days}` : ''}</td><td>${status}</td>`;
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  const all = $('#bulkPickAllFiles');
  if (all) all.addEventListener('change', () => { $all('.bulk-file-pick').forEach(c => { c.checked = all.checked; }); });
  $('#bulkSaveBtn').classList.toggle('hidden', !choosing);
}

$('#bulkSaveBtn').addEventListener('click', async () => {
  const picked = $all('.bulk-file-pick:checked');
  if (!picked.length){ alert('علّم على ملف واحد على الأقل عشان يتحفظ'); return; }
  const warnUpdate = picked.filter(c => c.dataset.update === '1').length;
  if (warnUpdate && !confirm(`${warnUpdate} ملف هيحدّث سجلات محفوظة قبل كده (البيانات القديمة لنفس القسم والفترة هتتستبدل). تكمل؟`)) return;
  $('#bulkSaveStatus').textContent = 'جارٍ الحفظ...';
  const fd = bulkFormData();
  fd.append('selected', JSON.stringify(picked.map(c => Number(c.value))));
  const res = await fetch('/api/bulk_import/save', {method: 'POST', body: fd});
  const data = await readJSON(res);
  if (!res.ok){ $('#bulkSaveStatus').textContent = data.error || 'حدث خطأ أثناء الحفظ'; return; }
  const failed = data.files.filter(f => !f.ok);
  $('#bulkSaveStatus').innerHTML = `تم حفظ <b>${data.saved}</b> قسم ✓` +
    (failed.length ? ` - ${failed.length} ملف متحفظش (مكتوب السبب في الجدول)` : '') +
    (can('edit') ? ' - تقدر تفتح أي واحد من تبويب "السجل المحفوظ" للمراجعة أو التعديل.'
                 : ' - السجلات دلوقتي مسودة عندك: ابعتها للمشرف من تبويب "المطلوب مني".');
  updateTodoCount();
  // files left unticked stay in the table (unticked) and can still be saved
  renderBulkPreview(data.files);
});

// ---------- approval path ----------
const WF = window.WORKFLOW;

// Refresh the shown sheet's status/buttons (after a save or an action) without
// rebuilding the grid.
async function refreshPeriodState(){
  if (!currentPeriodId) return;
  const res = await fetch(`/api/periods/${currentPeriodId}`);
  if (!res.ok) return;
  currentPeriod = (await res.json()).period;
  applyGridEditable();
  renderStatusBar();
  updateTodoCount();
}

function renderStatusBar(){
  const bar = $('#periodStatusBar');
  if (!currentPeriod){
    bar.className = 'status-bar' + (can('enter') ? '' : ' hidden');
    bar.innerHTML = '<span class="hint">السجل ده لسه متحفظش - اضغط "حفظ البيانات" تحت، وبعدها هتظهر هنا أزرار الإرسال.</span>';
    return;
  }
  const p = currentPeriod;
  bar.className = 'status-bar st-bar-' + p.status;
  bar.innerHTML = `<div><b>حالة السجل:</b> ${statusBadge(p.status, p.status_label)}` +
    (p.status_by ? ` <span class="hint">(${esc(p.status_by)} - ${esc(p.status_at || '')})</span>` : '') + '</div>' +
    (p.status_note ? `<div class="status-note"><b>ملاحظة:</b> ${esc(p.status_note)}</div>` : '');
  const btns = document.createElement('div');
  btns.className = 'form-row';
  p.actions.forEach(a => {
    const b = document.createElement('button');
    b.textContent = WF.actions[a].label;
    b.className = ['approve', 'send', 'forward', 'forward_admin'].includes(a) ? 'primary' : '';
    b.addEventListener('click', async () => {
      if (gridDirty && p.can_edit && !['return_worker', 'return_supervisor', 'return_general'].includes(a)){
        alert('في تعديلات لسه متحفظتش - اضغط "حفظ البيانات" الأول');
        return;
      }
      if (await runWorkflow([p.id], a)) refreshPeriodState();
    });
    btns.appendChild(b);
  });
  bar.append(btns);
}

// Asks for the note/confirmation an action needs, then sends it. true = done.
async function runWorkflow(ids, action, skipped = 0){
  const spec = WF.actions[action];
  const what = (ids.length > 1 ? `${ids.length} سجل` : 'السجل') +
    (skipped ? ` (${skipped} من المحدد حالتهم متنفعش وهيفضلوا زي ما هم)` : '');
  let note = '';
  if (spec.note){
    // optional: may be left empty; Cancel stops
    note = prompt(`${spec.label} ${what} - اكتب السبب / المطلوب تصليحه (اختياري):`, '');
    if (note === null) return false;
  } else {
    let msg = `${spec.label} ${what}؟`;
    if (action === 'approve') msg += '\nبعد الاعتماد السجل هيتقفل ومحدش يقدر يعدله إلا لو المدير لغى الاعتماد.';
    if (action === 'send') msg += '\nبعد الإرسال مش هتقدر تعدل إلا لو المشرف رجّعه لك.';
    if (!confirm(msg)) return false;
  }
  const {ok} = await sendJSON('/api/periods/workflow', 'POST', {period_ids: ids, action, note});
  if (ok) updateTodoCount();
  return ok;
}

// ---------- payroll report ----------
let payPeriodPicked = null;

function initPayroll(){
  renderSectionPicks($('#paySections'), 'pay-sec');
  if (!$('#payMonth').value) $('#payMonth').value = thisMonth();
  updatePayCount();
}

// Which start dates apply (2-week / monthly) follows the ticked sections.
function updatePayCount(){
  const sel = $all('.pay-sec:checked');
  const hasBi = sel.some(c => c.dataset.kind === 'biweekly');
  const hasMo = sel.some(c => c.dataset.kind === 'monthly');
  $('#payBiStartWrap').classList.toggle('hidden', !hasBi);
  $('#payMoStartWrap').classList.toggle('hidden', !hasMo);
  $('#payPickCount').textContent = sel.length ? `${sel.length} قسم متحدد` : 'مفيش أقسام متحددة';
  setDropSummary('#paySectionsSummary', sel);
  syncGroupPicks($('#paySections'), 'pay-sec');
}

function payPeriod(which){
  if (!$('#payMonth').value) $('#payMonth').value = thisMonth();
  const d = periodDates($('#payMonth').value, which);
  if (!d) return;
  pickSections('pay-sec', which === 'first' ? (k => k === 'biweekly') : (() => true));
  $('#payBiStart').value = d.bi;
  $('#payMoStart').value = d.mo;
  $('#payEnd').value = d.end;
  payPeriodPicked = which;
  updatePayCount();
}

$all('[data-pay-pick]').forEach(b => b.addEventListener('click', () => {
  if (b.dataset.payPick === 'none'){ payPeriodPicked = null; pickSections('pay-sec', () => false); updatePayCount(); }
  else payPeriod(b.dataset.payPick);
}));
$('#payMonth').addEventListener('change', () => { if (payPeriodPicked) payPeriod(payPeriodPicked); });
$('#paySections').addEventListener('change', updatePayCount);

function payParams(){
  const sel = $all('.pay-sec:checked');
  if (!sel.length){ alert('اختر قسم واحد على الأقل'); return null; }
  const params = new URLSearchParams({end: $('#payEnd').value, section_ids: sel.map(c => c.value).join(',')});
  const needBi = sel.some(c => c.dataset.kind === 'biweekly'), needMo = sel.some(c => c.dataset.kind === 'monthly');
  if (!$('#payEnd').value || (needBi && !$('#payBiStart').value) || (needMo && !$('#payMoStart').value)){
    alert('اختر تاريخ البداية والنهاية'); return null;
  }
  if (needBi) params.set('biweekly_start', $('#payBiStart').value);
  if (needMo) params.set('monthly_start', $('#payMoStart').value);
  return params;
}

$('#payShowBtn').addEventListener('click', async () => {
  const params = payParams();
  if (!params) return;
  $('#payStatus').textContent = 'جارٍ تجهيز التقرير...';
  const res = await fetch(`/api/payroll?${params}`);
  const data = await readJSON(res);
  if (!res.ok){ $('#payStatus').textContent = data.error || 'حدث خطأ'; return; }
  $('#payStatus').textContent = '';
  renderPayroll(data);
});

$('#payExcelBtn').addEventListener('click', async () => {
  const params = payParams();
  if (!params) return;
  params.set('format', 'xlsx');
  $('#payStatus').textContent = 'جارٍ تجهيز الملف...';
  const ok = await downloadFile(`/api/payroll?${params}`, 'تقرير_المرتبات.xlsx');
  $('#payStatus').textContent = ok ? 'تم ✓' : '';
});

function payNum(v){ return v ? (Math.round(v * 100) / 100) : ''; }

// Why a sheet isn't counted yet: still being filled/reviewed, or waiting for مدير.
const WAITING_APPROVAL = 'reviewed';
function payFmt(iso){ return `${iso.slice(8, 10)}/${iso.slice(5, 7)}`; }
function paySheet(p){
  return `${payFmt(p.start_date)} - ${payFmt(p.end_date)}${p.title ? ' (' + esc(p.title) + ')' : ''}` +
    ` <span class="hint">- ${esc(p.status_label)}</span>`;
}

// A titled list, or nothing when empty.
function payGroup(title, cls, items){
  return items.length ? `<div class="pay-group ${cls}"><b>${title}</b><ul>${items.map(i => `<li>${i}</li>`).join('')}</ul></div>` : '';
}

function renderPayroll(data){
  const fmt = payFmt;
  // sections in the report with something missing - split by reason
  const underReview = [], waiting = [], gaps = [];
  data.sections.forEach(s => {
    s.pending.filter(p => p.status !== WAITING_APPROVAL).forEach(p => underReview.push(`<b>${esc(s.name)}</b>: ${paySheet(p)}`));
    s.pending.filter(p => p.status === WAITING_APPROVAL).forEach(p => waiting.push(`<b>${esc(s.name)}</b>: ${paySheet(p)}`));
    if (s.uncovered.length) gaps.push(`<b>${esc(s.name)}</b>: ` +
      s.uncovered.map(([a, b]) => a === b ? fmt(a) : `${fmt(a)} - ${fmt(b)}`).join('، '));
  });
  const problems = [...underReview, ...waiting, ...gaps];
  // sections left out of the report - each on its own line, grouped by why
  const sk = data.skipped || [];
  const skNone = sk.filter(s => !s.pending.length).map(s => `<b>${esc(s.name)}</b>`);
  const skReview = [], skWaiting = [];
  sk.forEach(s => s.pending.forEach(p =>
    (p.status === WAITING_APPROVAL ? skWaiting : skReview).push(`<b>${esc(s.name)}</b>: ${paySheet(p)}`)));
  const skipped = sk.length ? `<div class="scan-banner pay-skipped"><b>أقسام مش في التقرير (${sk.length}) - ملهاش سجل معتمد في الفترة دي:</b>` +
    payGroup('مفيش سجل خالص للفترة دي', 'none', skNone) +
    payGroup('لسه تحت المراجعة (عند العامل أو المشرف)', 'review', skReview) +
    payGroup('اتبعت للاعتماد ومستني المدير', 'waiting', skWaiting) + '</div>' : '';
  if (!data.sections.length){
    $('#payWarnings').innerHTML = '<div class="scan-banner warn">مفيش ولا قسم من المختارين ليه سجل معتمد في الفترة دي.</div>' + skipped;
    $('#payResult').innerHTML = '';
    return;
  }
  $('#payWarnings').innerHTML = (problems.length
    ? `<div class="scan-banner warn">⚠ التقرير ده <b>ناقص</b> - راجع قبل الصرف:` +
      payGroup('سجلات لسه تحت المراجعة (مش محسوبة)', 'review', underReview) +
      payGroup('سجلات اتبعتت للاعتماد ومستنية المدير (مش محسوبة)', 'waiting', waiting) +
      payGroup('أيام مفيهاش أي سجل', 'none', gaps) + '</div>'
    : `<div class="scan-banner good">✓ كل الأقسام اللي في التقرير ليها سجلات معتمدة لكل أيام الفترة.</div>`) + skipped;

  // on screen: only the status columns that have something (Excel shows them all)
  const cols = data.columns.filter(c => data.totals.counts[c]);
  const head = ['م', 'الاسم', 'الوظيفه', ...cols, 'السهر', 'الخصم', 'الحافز', 'المواصلات', ...(data.has_scan ? ['حضور بدون بصمة'] : []), 'ملاحظات'];
  const cells = (e) => [...cols.map(c => e.counts[c] || ''), payNum(e.sahar), payNum(e.khasm), payNum(e.hafez),
    payNum(e.transport), ...(data.has_scan ? [e.no_scan || ''] : [])];
  let html = '';
  const kindName = {biweekly: 'أسبوعين', monthly: 'شهري'};
  data.blocks.forEach(s => {
    const from = s.group
      ? `${s.sections.length} أقسام - ` + s.starts.map(([k, d]) => (s.starts.length > 1 ? kindName[k] + ' ' : '') + `من ${payFmt(d)}`).join('، ')
      : `من ${payFmt(s.sections[0].start_date)}`;
    html += `<h4>${esc(s.name)} <span class="hint">(${from} لـ ${payFmt(data.end_date)} - ${s.approved_count} سجل معتمد)</span></h4>` +
      `<table class="simple-table pay-table"><thead><tr>${head.map(h => `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>`;
    s.employees.forEach((e, i) => {
      html += `<tr><td>${i + 1}</td><td>${esc(e.name)}${e.active ? '' : ' <span class="hint">(اتشال من القسم)</span>'}</td>` +
        `<td>${esc(e.job_title || '')}</td>${cells(e).map(v => `<td>${v}</td>`).join('')}<td class="hint">${esc(e.notes)}</td></tr>`;
    });
    html += `<tr class="pay-total"><td colspan="3">إجمالي ${esc(s.name)}</td>${cells(s.totals).map(v => `<td>${v}</td>`).join('')}<td></td></tr>` +
      '</tbody></table>';
  });
  if (data.blocks.length > 1){
    html += `<table class="simple-table pay-table"><tbody><tr class="pay-total"><td colspan="3">الإجمالي العام (${data.totals.employees} موظف)</td>` +
      `${cells(data.totals).map(v => `<td>${v}</td>`).join('')}<td></td></tr></tbody></table>`;
  }
  $('#payResult').innerHTML = html;
}

// ---------- own password ----------
$('#changePasswordBtn').addEventListener('click', () => {
  ['#pwCurrent', '#pwNew', '#pwNew2'].forEach(s => { $(s).value = ''; });
  $('#passwordModal').classList.remove('hidden');
});
$('#passwordCloseBtn').addEventListener('click', () => $('#passwordModal').classList.add('hidden'));
$('#pwSaveBtn').addEventListener('click', async () => {
  if ($('#pwNew').value !== $('#pwNew2').value){ alert('كلمتين السر الجديدة مش متطابقين'); return; }
  const {ok} = await sendJSON('/api/me/password', 'POST', {current_password: $('#pwCurrent').value, new_password: $('#pwNew').value});
  if (ok){ $('#passwordModal').classList.add('hidden'); alert('تم تغيير كلمة السر ✓'); }
});

// ---------- users (مدير only) ----------
const ROLE_LABELS = {worker: 'عامل', supervisor: 'مشرف', general: 'مشرف عام', admin: 'مدير', accountant: 'حسابات'};
let allTypesForUsers = [];

function userFields(u){
  // Builds the editable controls for one user (or the "new user" form when u is null).
  const box = document.createElement('div');
  box.className = 'user-fields';
  const role = document.createElement('select');
  // مشرف عام: عامل / مشرف / حسابات only
  Object.entries(ROLE_LABELS).filter(([v]) => window.ME.role === 'admin' || ['worker', 'supervisor', 'accountant'].includes(v))
    .forEach(([v, l]) => {
      const o = document.createElement('option'); o.value = v; o.textContent = l; role.appendChild(o);
    });
  role.value = u ? u.role : 'worker';
  const allSec = document.createElement('input');
  allSec.type = 'checkbox';
  allSec.checked = u ? u.all_sections : false;
  const scanner = document.createElement('input');
  scanner.type = 'checkbox';
  scanner.checked = u ? u.can_scanner : false;
  const picks = document.createElement('div');
  picks.className = 'section-picks';
  allTypesForUsers.forEach(t => {
    const l = document.createElement('label');
    l.innerHTML = `<input type="checkbox" value="${t.id}" ${u && u.section_ids.includes(t.id) ? 'checked' : ''}> ${esc(t.name)}`;
    picks.appendChild(l);
  });
  const sync = () => {
    const isAdmin = role.value === 'admin';
    allSec.disabled = isAdmin || !window.ME.all_sections;  // can't give more than you have
    const noScanner = role.value === 'worker' || role.value === 'accountant';
    scanner.disabled = isAdmin || noScanner || (window.ME.role !== 'admin' && !CAN.has('scanner'));
    if (noScanner) scanner.checked = false;
    picks.style.display = (isAdmin || allSec.checked) ? 'none' : '';
  };
  role.addEventListener('change', sync);
  allSec.addEventListener('change', sync);
  const row1 = document.createElement('div');
  row1.className = 'form-row';
  row1.append('الصلاحية: ', role);
  const l1 = document.createElement('label'); l1.append(allSec, ' كل الأقسام');
  const l2 = document.createElement('label'); l2.append(scanner, ' صلاحية البصمة');
  row1.append(l1, l2);
  box.append(row1, picks);
  sync();
  box.values = () => ({
    role: role.value,
    all_sections: allSec.checked,
    can_scanner: scanner.checked,
    section_ids: Array.from(picks.querySelectorAll('input:checked')).map(i => Number(i.value)),
  });
  return box;
}

async function loadUsers(){
  const [typesRes, usersRes] = await Promise.all([fetch('/api/logbook_types'), fetch('/api/users')]);
  allTypesForUsers = await typesRes.json();
  const users = await usersRes.json();

  const form = $('#newUserForm');
  form.innerHTML = '';
  const row = document.createElement('div');
  row.className = 'form-row';
  const uname = Object.assign(document.createElement('input'), {type: 'text', placeholder: 'اسم المستخدم (للدخول)'});
  const dname = Object.assign(document.createElement('input'), {type: 'text', placeholder: 'الاسم الظاهر'});
  const pw = Object.assign(document.createElement('input'), {type: 'password', placeholder: 'كلمة السر (6 على الأقل)', autocomplete: 'new-password'});
  row.append(uname, dname, pw);
  const fields = userFields(null);
  const addBtn = Object.assign(document.createElement('button'), {className: 'primary', textContent: 'إضافة المستخدم'});
  addBtn.addEventListener('click', async () => {
    const {ok} = await sendJSON('/api/users', 'POST', {username: uname.value, display_name: dname.value, password: pw.value, ...fields.values()});
    if (ok) loadUsers();
  });
  form.append(row, fields, addBtn);

  const table = $('#usersTable');
  table.innerHTML = '<thead><tr><th>المستخدم</th><th>الصلاحيات والأقسام</th><th>نشط</th><th></th></tr></thead>';
  const tbody = document.createElement('tbody');
  users.forEach(u => {
    const tr = document.createElement('tr');
    const tdName = document.createElement('td');
    const dn = Object.assign(document.createElement('input'), {type: 'text', value: u.display_name, title: 'الاسم الظاهر'});
    // the login name: editable; the user logs in with the new one from then on
    const un = Object.assign(document.createElement('input'), {type: 'text', value: u.username, title: 'اسم المستخدم (للدخول)',
                                                                className: 'username-input', dir: 'auto'});
    tdName.append(dn, Object.assign(document.createElement('div'), {className: 'hint', textContent: 'اسم الدخول:'}), un);
    const tdFields = document.createElement('td');
    const f = userFields(u);
    tdFields.appendChild(f);
    const tdActive = document.createElement('td');
    const active = Object.assign(document.createElement('input'), {type: 'checkbox', checked: u.active});
    tdActive.appendChild(active);
    const tdAct = document.createElement('td');
    const save = Object.assign(document.createElement('button'), {className: 'primary', textContent: 'حفظ'});
    save.addEventListener('click', async () => {
      const body = {display_name: dn.value, active: active.checked, ...f.values()};
      const newName = un.value.trim();
      if (newName !== u.username){
        if (!confirm(`تغيير اسم الدخول من "${u.username}" لـ "${newName}"؟\nمن بعدها لازم يدخل بالاسم الجديد (كلمة السر زي ما هي).`)) return;
        body.username = newName;
      }
      const {ok} = await sendJSON(`/api/users/${u.id}`, 'PUT', body);
      if (ok){
        if (body.username) alert(`اسم الدخول بقى "${newName}" ✓`);
        loadUsers();
      }
    });
    const reset = Object.assign(document.createElement('button'), {textContent: 'كلمة سر جديدة'});
    reset.addEventListener('click', async () => {
      const p = prompt(`كلمة السر الجديدة لـ ${u.display_name} (6 على الأقل):`);
      if (!p) return;
      const {ok} = await sendJSON(`/api/users/${u.id}/password`, 'POST', {password: p});
      if (ok) alert('تم تغيير كلمة السر ✓ (هيتطلب منه يسجل دخول تاني)');
    });
    tdAct.append(save, reset);
    tr.append(tdName, tdFields, tdActive, tdAct);
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
}

// ---------- fingerprint device (automatic pull) ----------
function describeSync(st){
  if (!st.configured) return can('manage')
    ? '⚠ لسه محددتش عنوان جهاز البصمة - افتح "إعدادات الجهاز والتأخير" تحت واكتب الـ IP.'
    : '⚠ جهاز البصمة لسه متضبطش - المدير يحدد عنوانه من الإعدادات.';
  let t = `الجهاز: <b dir="ltr">${esc(st.device_ip)}</b> - السحب التلقائي كل ليلة الساعة <b>${esc(st.sync_time)}</b>. `;
  if (st.last_sync_at){
    t += st.last_sync_ok
      ? `<span class="ok-text">آخر سحب: ${esc(st.last_sync_at)} ✓</span>`
      : `<span class="bad-text">آخر محاولة: ${esc(st.last_sync_at)} ✗</span>`;
    if (st.last_sync_message) t += `<br><span class="hint">${esc(st.last_sync_message)}</span>`;
  } else {
    t += 'لسه محصلش سحب من الجهاز.';
  }
  if (st.name_map) t += `<br>أرقام الجهاز المعروفة من ZKTime: ${st.name_map} اسم`;
  if (st.next_pull) t += `<br><span class="hint">ساعة السيرفر دلوقتي: ${esc(st.server_now)} - السحب التلقائي الجاي: ` +
    (st.next_pull <= st.server_now ? 'دلوقتي (في خلال دقيقة)' : esc(st.next_pull)) + '</span>';
  if (st.punches) t += `<br>البصمات المحفوظة من الجهاز: ${st.punches} (من ${esc(st.first_date)} إلى ${esc(st.last_date)})`;
  if (st.unlinked) t += `<br><b class="bad-text">${st.unlinked} اسم على الجهاز محتاج ربط بموظف</b>` +
    (can('scanner_import') ? ' - تحت.' : ' - المدير يربطهم.');
  return t;
}

async function loadDeviceStatus(){
  const res = await fetch('/api/device/status');
  if (!res.ok) return;
  $('#deviceStatus').innerHTML = describeSync(await res.json());
}

async function loadDeviceSettings(){
  const res = await fetch('/api/device/settings');
  if (!res.ok) return;
  const d = await res.json();
  const enc = $('#devEncoding');
  enc.innerHTML = '';
  Object.entries(d.encodings).forEach(([v, l]) => enc.appendChild(Object.assign(document.createElement('option'), {value: v, textContent: l})));
  $('#devIp').value = d.device_ip || '';
  $('#devPort').value = d.device_port || '4370';
  $('#devKey').value = '';
  $('#devKey').placeholder = d.has_comm_key ? 'متسجلة - سيبها فاضية = من غير تغيير' : '0 (الافتراضي)';
  $('#devSerial').value = d.device_serial || '';
  enc.value = d.device_encoding || 'UTF-8';
  $('#devSyncTime').value = d.sync_time || '23:00';
  $('#devOutAfter').value = d.out_after || '12:00';
  $('#devWorkStart').value = d.work_start || '';
  $('#devGrace').value = d.late_grace_min || '15';
  if (!d.device_ip) $('#deviceSettingsBox').open = true;
}

$('#deviceSaveBtn').addEventListener('click', async () => {
  const body = {
    device_ip: $('#devIp').value.trim(), device_port: $('#devPort').value, device_serial: $('#devSerial').value.trim(),
    device_encoding: $('#devEncoding').value, sync_time: $('#devSyncTime').value, out_after: $('#devOutAfter').value,
    work_start: $('#devWorkStart').value, late_grace_min: $('#devGrace').value,
  };
  if ($('#devKey').value) body.device_comm_key = $('#devKey').value;
  const {ok} = await sendJSON('/api/device/settings', 'PUT', body);
  if (!ok) return;
  $('#deviceSaveMsg').textContent = 'اتحفظ ✓ - اضغط "سحب البصمات من الجهاز الآن" عشان تجرب الاتصال';
  loadDeviceSettings();
  loadDeviceStatus();
});

// مشرف عام: "سحب الآن" next to تقرير البصمة (the مدير has it in the device card)
if (can('pull') && !can('manage')) $('#fpPullBtn').classList.remove('hidden');
$('#fpPullBtn').addEventListener('click', async ev => {
  ev.stopPropagation();  // it sits in the card's title, which folds the card on click
  const btn = $('#fpPullBtn');
  btn.disabled = true;
  $('#fpPullMsg').textContent = 'جارٍ الاتصال بالجهاز وقراية البصمات... (ممكن ياخد دقيقة)';
  try {
    const res = await fetch('/api/device/pull', {method: 'POST'});
    const d = await readJSON(res);
    $('#fpPullMsg').textContent = d.message || d.error || (res.ok ? 'تم ✓' : 'مقدرتش أسحب من الجهاز');
    $('#fpPullMsg').closest('.card').classList.remove('folded');  // show the result even if the card was folded
    if (res.ok && $('#fpReportStart').value && $('#fpReportEnd').value) loadFpReport();
  } catch (e){
    $('#fpPullMsg').textContent = 'مقدرتش أوصل للسيرفر - جرّب تاني';
  } finally {
    btn.disabled = false;
  }
});

$('#devicePullBtn').addEventListener('click', async () => {
  const btn = $('#devicePullBtn');
  btn.disabled = true;
  $('#devicePullMsg').textContent = 'جارٍ الاتصال بالجهاز وقراية البصمات... (ممكن ياخد دقيقة)';
  try {
    const res = await fetch('/api/device/pull', {method: 'POST'});
    const d = await readJSON(res);
    $('#devicePullMsg').textContent = d.message || d.error || '';
    if (d.status) $('#deviceStatus').innerHTML = describeSync(d.status);
    if ($('#devicePullsBox').open) loadDevicePulls();
    if (res.ok){
      loadDeviceUnlinked();
      loadScanImports();
      if ($('#fpReportTable').innerHTML) loadFpReport();
    }
  } finally {
    btn.disabled = false;
  }
});

// ---------- device number -> name -> employee (view / edit) ----------
let deviceMap = null;

$('#deviceMapBox').addEventListener('toggle', () => { if ($('#deviceMapBox').open) loadDeviceMap(); });
$('#deviceMapSearch').addEventListener('input', renderDeviceMap);
$('#deviceMapFilter').addEventListener('change', renderDeviceMap);

async function loadDeviceMap(){
  const res = await fetch('/api/device/mapping');
  if (!res.ok) return;
  deviceMap = await res.json();
  renderDeviceMap();
}

function renderDeviceMap(){
  if (!deviceMap) return;
  const rows = deviceMap.rows;
  const n = st => rows.filter(r => r.state === st).length;
  $('#deviceMapCount').textContent = `(${rows.length} رقم - ${n('linked')} مربوط` +
    (n('unlinked') ? `، ${n('unlinked')} مش مربوط` : '') + ')';
  const q = $('#deviceMapSearch').value.trim();
  const f = $('#deviceMapFilter').value;
  const editable = can('scanner_import');
  const table = $('#deviceMapTable');
  table.innerHTML = '<thead><tr><th>الرقم</th><th>الاسم</th><th>الموظف في البرنامج</th><th>بصمات</th><th></th></tr></thead>';
  const tbody = document.createElement('tbody');
  const empName = Object.fromEntries(deviceMap.employees.map(e => [e.id, `${e.name} - ${e.type_name}`]));
  rows.filter(r => (!f || r.state === f) && (!q || r.pin.includes(q) || r.name.includes(q) ||
                   (r.employee_id && (empName[r.employee_id] || '').includes(q)))).forEach(r => {
    const tr = document.createElement('tr');
    tr.className = 'map-' + r.state;
    tr.innerHTML = `<td dir="ltr">${esc(r.pin)}</td><td></td><td></td><td>${r.punches || ''}</td><td></td>`;
    if (!editable){
      tr.children[1].textContent = r.name;
      tr.children[2].textContent = r.state === 'linked' ? (empName[r.employee_id] || '') : r.state === 'ignored' ? 'مش موظف عندنا' : '—';
      tbody.appendChild(tr);
      return;
    }
    const name = Object.assign(document.createElement('input'), {type: 'text', className: 'map-name', value: r.name,
      placeholder: r.device_name || 'من غير اسم'});
    const sel = document.createElement('select');
    sel.appendChild(Object.assign(document.createElement('option'), {value: '', textContent: '— مش مربوط —'}));
    sel.appendChild(Object.assign(document.createElement('option'), {value: 'ignore', textContent: '✗ مش موظف عندنا'}));
    deviceMap.employees.forEach(e => sel.appendChild(Object.assign(document.createElement('option'), {value: e.id, textContent: empName[e.id]})));
    sel.value = r.state === 'linked' ? r.employee_id : r.state === 'ignored' ? 'ignore' : '';
    const save = Object.assign(document.createElement('button'), {textContent: 'حفظ', className: 'primary hidden'});
    const changed = () => save.classList.toggle('hidden', name.value.trim() === r.name && sel.value === String(r.state === 'linked' ? r.employee_id : r.state === 'ignored' ? 'ignore' : ''));
    name.addEventListener('input', changed);
    sel.addEventListener('change', changed);
    save.addEventListener('click', async () => {
      const link = sel.value === '' ? null : sel.value === 'ignore' ? 'ignore' : Number(sel.value);
      const {ok, data} = await sendJSON('/api/device/mapping', 'PUT', {pin: r.pin, name: name.value, link});
      if (!ok) return;
      if (data.added_scans) $('#devicePullMsg').textContent = `اتحفظ ✓ - ${data.added_scans} بصمة اتضافت للمراجعة`;
      loadDeviceMap();
      loadDeviceStatus();
      loadDeviceUnlinked();
    });
    tr.children[1].appendChild(name);
    tr.children[2].appendChild(sel);
    tr.children[4].appendChild(save);
    if (!r.punches && !r.device_name){
      const del = Object.assign(document.createElement('button'), {textContent: '✕', title: 'شيل الرقم من القايمة'});
      del.addEventListener('click', async () => {
        if (!confirm(`شيل الرقم ${r.pin} (${r.name}) من القايمة؟`)) return;
        const res = await fetch(`/api/device/mapping/${encodeURIComponent(r.pin)}`, {method: 'DELETE'});
        const d = await readJSON(res);
        if (!res.ok){ alert(d.error || 'حدث خطأ'); return; }
        loadDeviceMap();
      });
      tr.children[4].appendChild(del);
    }
    tbody.appendChild(tr);
  });
  if (!tbody.children.length) tbody.innerHTML = '<tr><td colspan="5" class="hint">مفيش نتايج</td></tr>';
  table.appendChild(tbody);
}

$('#deviceMapAddBtn').addEventListener('click', async () => {
  const pin = $('#deviceMapNewPin').value.trim(), name = $('#deviceMapNewName').value.trim();
  if (!pin || !name){ alert('اكتب الرقم والاسم'); return; }
  if (deviceMap && deviceMap.rows.some(r => r.pin === pin) && !confirm(`الرقم ${pin} موجود - تغيّر اسمه لـ "${name}"؟`)) return;
  const existing = deviceMap && deviceMap.rows.find(r => r.pin === pin);
  const link = existing ? (existing.state === 'linked' ? existing.employee_id : existing.state === 'ignored' ? 'ignore' : null) : null;
  const {ok} = await sendJSON('/api/device/mapping', 'PUT', {pin, name, link});
  if (!ok) return;
  $('#deviceMapNewPin').value = $('#deviceMapNewName').value = '';
  loadDeviceMap();
});

// ---------- pull log ----------
$('#devicePullsBox').addEventListener('toggle', () => { if ($('#devicePullsBox').open) loadDevicePulls(); });

async function loadDevicePulls(){
  const res = await fetch('/api/device/pulls');
  if (!res.ok) return;
  const rows = await res.json();
  $('#devicePullsCount').textContent = rows.length ? `(${rows.length})` : '';
  const trig = {auto: 'تلقائي', manual: 'سحب الآن', old: 'قديم'};
  const table = $('#devicePullsTable');
  table.innerHTML = '<thead><tr><th>الوقت</th><th>النوع</th><th>بصمات جديدة</th><th>أيامها</th><th>النتيجة</th><th></th></tr></thead>';
  const tbody = document.createElement('tbody');
  const f = iso => iso ? fmtDMY(new Date(iso + 'T00:00:00')) : '';
  rows.forEach(r => {
    const tr = document.createElement('tr');
    tr.className = r.deleted_at ? 'pull-deleted' : (r.ok ? '' : 'pull-bad');
    const days = r.first_date ? (r.first_date === r.last_date ? f(r.first_date) : `${f(r.first_date)} - ${f(r.last_date)}`) : '';
    const result = r.deleted_at ? `اتمسح ${esc(r.deleted_at)}` : (r.ok ? '✓' : `✗ ${esc(r.message || '')}`);
    tr.innerHTML = `<td>${esc(r.at)}</td><td>${trig[r.trigger] || esc(r.trigger)}${r.user_name ? ' - ' + esc(r.user_name) : ''}</td>` +
      `<td>${r.new_punches || 0}</td><td>${days}</td><td title="${esc(r.message || '')}">${result}</td><td></td>`;
    if (can('scanner_import') && r.ok && r.new_punches && !r.deleted_at){
      const del = Object.assign(document.createElement('button'), {textContent: 'مسح', className: 'danger'});
      del.addEventListener('click', async () => {
        if (!confirm(`مسح سحب ${r.at} (${r.new_punches} بصمة${days ? '، أيام ' + days : ''})؟\n` +
                     'البصمات دي هتتشال من المراجعة والتقارير. السحب الجاي من الجهاز هيرجّعها تاني.')) return;
        const res2 = await fetch(`/api/device/pulls/${r.id}`, {method: 'DELETE'});
        const d = await readJSON(res2);
        if (!res2.ok){ alert(d.error || 'حدث خطأ'); return; }
        $('#devicePullMsg').textContent = `اتمسح ✓ - ${d.punches} بصمة`;
        loadDevicePulls();
        loadDeviceStatus();
        if ($('#fpReportTable').innerHTML) loadFpReport();
      });
      tr.lastElementChild.appendChild(del);
    }
    tbody.appendChild(tr);
  });
  if (!rows.length) tbody.innerHTML = '<tr><td colspan="6" class="hint">لسه محصلش سحب من الجهاز</td></tr>';
  table.appendChild(tbody);
}

// ---------- company buses ----------
$('#busBtn').addEventListener('click', loadBusReport);

// One Excel file: fingerprint summary + day by day, buses summary + day by day + riders.
function exportFingerprintExcel(start, end, typeId){
  if (!start || !end){ alert('اختر التاريخ'); return; }
  const params = new URLSearchParams({start, end});
  if (typeId) params.set('logbook_type_id', typeId);
  triggerExcelDownload(`/api/fingerprint_export?${params}`, `تقرير_البصمة_والأتوبيسات_${start}_الى_${end}.xlsx`);
}
$('#fpReportExportBtn').addEventListener('click', () =>
  exportFingerprintExcel($('#fpReportStart').value, $('#fpReportEnd').value, $('#fpReportType').value));


async function loadBusReport(){
  const start = $('#busStart').value, end = $('#busEnd').value;
  if (!start || !end){ alert('اختر التاريخ'); return; }
  const res = await fetch(`/api/bus_report?${new URLSearchParams({start, end})}`);
  const d = await readJSON(res);
  if (!res.ok){ alert(d.error || 'حدث خطأ'); return; }
  $('#busInfo').innerHTML = (d.covered_days ? '' : '<b class="bad-text">⚠ مفيش بيانات بصمة للأيام دي.</b> ') +
    `المجموعة = ركاب بصموا في خلال ${d.window} دقايق من بعض، وأقلها ${d.min_group} - أقل من كده الميعاد "مش واضح". ` +
    (d.on_time_by ? `في الميعاد = وصل لحد <b dir="ltr">${esc(d.on_time_by)}</b> (ميعاد بداية الشغل + السماح).`
                  : '<b>عشان يتحسب "في الميعاد / متأخر" المدير يحدد ميعاد بداية الشغل في إعدادات الجهاز.</b>') +
    (d.buses.length ? '' : ' <b>لسه مفيش خطوط متسجلة.</b>');
  const sum = $('#busSummary');
  sum.innerHTML = '<thead><tr><th>الخط</th><th>الركاب</th><th>متوسط الوصول</th><th>أيام وصل في الميعاد</th>' +
    '<th>أيام وصل متأخر</th><th>متوسط الانصراف</th><th>أيام</th></tr></thead>';
  const sb = document.createElement('tbody');
  d.buses.forEach(b => {
    const a = b.arrival, dp = b.departure;
    const cell = v => `<td class="bus-time">${v ? esc(v) : '—'}</td>`;
    const tr = document.createElement('tr');
    tr.title = 'دبل كليك: مواعيد كل راكب';
    tr.addEventListener('dblclick', () => openBusDetail(b.id, b.name, start, end));
    const count = (n, cls) => `<td>${n == null ? '—' : n ? `<span class="scan-chip ${cls}">${n}</span>` : '0'}</td>`;
    tr.innerHTML = `<td><b>${esc(b.name)}</b></td><td>${b.riders}</td>` + cell(a && a.avg) +
      count(a ? a.on_time : (d.on_time_by ? 0 : null), 'scan-ok') + count(a ? a.late : (d.on_time_by ? 0 : null), 'scan-no_scan') +
      cell(dp && dp.avg) + `<td>${a ? a.days : 0}</td>`;
    sb.appendChild(tr);
  });
  sum.appendChild(sb);

  const t = $('#busDays');
  t.innerHTML = '<thead><tr><th>التاريخ</th><th>اليوم</th><th>الخط</th><th>الوصول</th><th>مع المجموعة</th><th>خارج المجموعة (وصول)</th>' +
    '<th>الانصراف</th><th>مع المجموعة</th><th>خارج المجموعة (انصراف)</th></tr></thead>';
  const tb = document.createElement('tbody');
  let lastDate = null;
  const people = list => list.map(p => `${esc(p.name)} <span dir="ltr">${esc(p.time)}</span>`).join('، ');
  d.days.forEach(r => {
    const tr = document.createElement('tr');
    if (r.date !== lastDate) tr.className = 'bus-first';
    tr.title = 'دبل كليك: مواعيد كل راكب في اليوم ده';
    tr.addEventListener('dblclick', () => openBusDetail(r.bus_id, r.bus, r.date, r.date));
    const dt = new Date(r.date + 'T00:00:00');
    const side = s2 => `<td class="bus-time${s2.on_time === false ? ' bus-late' : ''}" title="${esc(s2.group.map(p => p.name + ' ' + p.time).join('\n'))}">` +
      `${s2.time ? esc(s2.time) + (s2.on_time === false ? ' متأخر' : '') : '<span class="hint">مش واضح</span>'}</td>` +
      `<td>${s2.group.length} من ${s2.scanned}</td><td class="bus-out">${people(s2.outliers)}</td>`;
    tr.innerHTML = `<td>${r.date !== lastDate ? fmtDMY(dt) : ''}</td><td>${r.date !== lastDate ? ARABIC_DAYS_JS[dt.getDay()] : ''}</td>` +
      `<td>${esc(r.bus)}</td>` + side(r.arrival) + side(r.departure);
    lastDate = r.date;
    tb.appendChild(tr);
  });
  if (!d.days.length) tb.innerHTML = '<tr><td colspan="9" class="hint">مفيش بصمات لركاب الأتوبيسات في الأيام دي</td></tr>';
  t.appendChild(tb);
}

// one bus: every rider's arrival / departure, day by day
let busDetailId = null;

function openBusDetail(busId, name, start, end){
  busDetailId = busId;
  $('#busDetailTitle').textContent = `${name} - مواعيد الركاب`;
  $('#busDetailStart').value = start;
  $('#busDetailEnd').value = end;
  $('#busDetailModal').classList.remove('hidden');
  loadBusDetail();
}
$('#busDetailCloseBtn').addEventListener('click', () => $('#busDetailModal').classList.add('hidden'));
$('#busDetailModal').addEventListener('click', e => { if (e.target.id === 'busDetailModal') $('#busDetailModal').classList.add('hidden'); });
$('#busDetailRefreshBtn').addEventListener('click', loadBusDetail);

async function loadBusDetail(){
  const start = $('#busDetailStart').value, end = $('#busDetailEnd').value;
  if (!busDetailId || !start || !end) return;
  const res = await fetch(`/api/bus_report?${new URLSearchParams({start, end, bus_id: busDetailId})}`);
  const d = await readJSON(res);
  if (!res.ok){ alert(d.error || 'حدث خطأ'); return; }
  const table = $('#busDetailTable');
  table.innerHTML = '<thead><tr><th>الراكب</th><th>حضور</th><th>مع الأتوبيس</th><th>انصراف</th><th>مع الأتوبيس</th></tr></thead>';
  const tbody = document.createElement('tbody');
  const mark = (time, withBus) => !time ? '<td class="hint">—</td>' :
    withBus ? '<td class="bus-ok">✓</td>' : '<td class="bus-alone">✗ لوحده</td>';
  d.days.forEach(r => {
    const dt = new Date(r.date + 'T00:00:00');
    const head = document.createElement('tr');
    head.className = 'bus-day';
    head.innerHTML = `<td>${ARABIC_DAYS_JS[dt.getDay()]} ${fmtDMY(dt)}</td>` +
      `<td class="bus-time" colspan="2">وصول الأتوبيس: ${r.arrival.time ? esc(r.arrival.time) : 'مش واضح'}</td>` +
      `<td class="bus-time" colspan="2">انصراف الأتوبيس: ${r.departure.time ? esc(r.departure.time) : 'مش واضح'}</td>`;
    tbody.appendChild(head);
    r.people.forEach(p => {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${esc(p.name)}</td><td class="bus-time">${p.in ? esc(p.in) : '<span class="hint">مبصمش</span>'}</td>` +
        mark(p.in, p.with_bus_in) +
        `<td class="bus-time">${p.out ? esc(p.out) : '<span class="hint">مبصمش</span>'}</td>` + mark(p.out, p.with_bus_out);
      tbody.appendChild(tr);
    });
  });
  if (!d.days.length) tbody.innerHTML = '<tr><td colspan="5" class="hint">مفيش بصمات لركاب الخط ده في الأيام دي</td></tr>';
  table.appendChild(tbody);
}

// riders editor
let busData = null;
$('#busRidersBox').addEventListener('toggle', () => { if ($('#busRidersBox').open) loadBusRiders(); });
$('#busRiderSearch').addEventListener('input', renderBusRiders);
$('#busRiderFilter').addEventListener('change', renderBusRiders);

async function loadBusRiders(){
  const res = await fetch('/api/buses');
  if (!res.ok) return;
  busData = await res.json();
  if (can('manage')){
    const st = await (await fetch('/api/device/settings')).json();
    $('#busWindow').value = st.bus_window_min || 10;
    $('#busMinGroup').value = st.bus_min_group || 3;
  }
  const f = $('#busRiderFilter');
  const keep = f.value;
  f.innerHTML = '<option value="">كل الموظفين</option><option value="none">من غير خط</option>';
  busData.buses.forEach(b => f.appendChild(Object.assign(document.createElement('option'), {value: b.id, textContent: b.name})));
  f.value = keep;
  const list = $('#busList');
  list.innerHTML = '';
  busData.buses.forEach(b => {
    const n = busData.employees.filter(e => e.bus_id === b.id).length;
    const chip = Object.assign(document.createElement('span'), {className: 'bus-chip'});
    if (can('manage')){
      const name = Object.assign(document.createElement('input'), {type: 'text', value: b.name});
      const save = Object.assign(document.createElement('button'), {textContent: 'حفظ', title: 'حفظ الاسم'});
      save.addEventListener('click', async () => { if ((await sendJSON(`/api/buses/${b.id}`, 'PUT', {name: name.value})).ok) loadBusRiders(); });
      const del = Object.assign(document.createElement('button'), {textContent: '✕', title: 'مسح الخط'});
      del.addEventListener('click', async () => {
        if (!confirm(`مسح "${b.name}"؟ ركابه (${n}) هيبقوا من غير خط.`)) return;
        const r = await fetch(`/api/buses/${b.id}`, {method: 'DELETE'});
        if (r.ok) loadBusRiders();
      });
      chip.append(name, ` (${n}) `, save, del);
    } else {
      chip.textContent = `${b.name} (${n})`;
    }
    list.appendChild(chip);
  });
  renderBusRiders();
}

function renderBusRiders(){
  if (!busData) return;
  const q = $('#busRiderSearch').value.trim(), f = $('#busRiderFilter').value;
  const withBus = busData.employees.filter(e => e.bus_id).length;
  $('#busRidersCount').textContent = `(${withBus} موظف على ${busData.buses.length} خط)`;
  const busName = Object.fromEntries(busData.buses.map(b => [b.id, b.name]));
  const table = $('#busRidersTable');
  table.innerHTML = '<thead><tr><th>الموظف</th><th>القسم</th><th>الخط</th></tr></thead>';
  const tbody = document.createElement('tbody');
  busData.employees.filter(e => (!q || e.name.includes(q)) &&
      (!f || (f === 'none' ? !e.bus_id : String(e.bus_id) === f))).forEach(e => {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td>${esc(e.name)}</td><td class="hint">${esc(e.type_name)}</td><td></td>`;
    if (can('manage')){
      const sel = document.createElement('select');
      sel.appendChild(Object.assign(document.createElement('option'), {value: '', textContent: '— من غير خط —'}));
      busData.buses.forEach(b => sel.appendChild(Object.assign(document.createElement('option'), {value: b.id, textContent: b.name})));
      sel.value = e.bus_id || '';
      sel.addEventListener('change', async () => {
        const bus_id = sel.value ? Number(sel.value) : null;
        const {ok} = await sendJSON('/api/buses/rider', 'PUT', {employee_id: e.id, bus_id});
        if (ok){ e.bus_id = bus_id; sel.style.outline = '2px solid var(--scan-ok)'; setTimeout(() => { sel.style.outline = ''; }, 800); }
        else sel.value = e.bus_id || '';
      });
      tr.lastElementChild.appendChild(sel);
    } else {
      tr.lastElementChild.textContent = busName[e.bus_id] || '—';
    }
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
}

$('#busAddBtn').addEventListener('click', async () => {
  const name = $('#busNewName').value.trim();
  if (!name) return;
  if ((await sendJSON('/api/buses', 'POST', {name})).ok){ $('#busNewName').value = ''; loadBusRiders(); }
});

$('#busSettingsSave').addEventListener('click', async () => {
  const {ok} = await sendJSON('/api/device/settings', 'PUT', {bus_window_min: $('#busWindow').value, bus_min_group: $('#busMinGroup').value});
  if (ok){ alert('اتحفظ ✓'); if ($('#busDays').innerHTML) loadBusReport(); }
});

// ---------- السجلات -> عرض قسم لأي فترة (view only, laid out like the sheet) ----------
function initSectionView(){
  const sel = $('#svType'), keep = sel.value;
  sel.innerHTML = '';
  logbookTypes.forEach(t => sel.appendChild(Object.assign(document.createElement('option'), {value: t.id, textContent: t.name})));
  if (keep) sel.value = keep;
  if (!$('#svStart').value) setQuickRange('sv', 'month');
  svPeriodButtons();
}
$('.tab-btn[data-tab="todo"]').addEventListener('click', initSectionView);
$('#svBtn').addEventListener('click', loadSectionView);
$('#svType').addEventListener('change', () => { svPeriodButtons(); if ($('#svGrid').innerHTML) loadSectionView(); });

const svKind = typeId => (logbookTypes.find(t => String(t.id) === String(typeId)) || {}).period_kind;
// A set period of this section's kind (2-week: الأولى / التانية; monthly: the whole month)?
function isSetPeriod(typeId, start, end){
  const kind = svKind(typeId);
  return Object.values(MONTH_PERIODS).some(m => kind === 'monthly'
    ? start === m.p1_start && end === m.p2_end
    : (start === m.p1_start && end === m.p1_end) || (start === m.p2_start && end === m.p2_end));
}
// العامل: 2-week section -> الأولى / التانية; monthly -> التانية only (= the whole month)
// Monthly sections are paid in الفترة التانية only: no "الفترة الأولى" button for them (anyone).
function svPeriodButtons(){
  const box = document.querySelector('.mp-pick[data-target="sv"]');
  if (!box) return;
  const monthly = svKind($('#svType').value) === 'monthly';
  box.querySelector('[data-mp="first"]').classList.toggle('hidden', monthly);
  // monthly: "الشهر كله" = the same dates as التانية; the worker only gets the saveable periods
  box.querySelector('[data-mp="month"]').classList.toggle('hidden', monthly || IS_WORKER);
}

async function loadSectionView(){
  if (!$('#svType').options.length) initSectionView();
  const start = $('#svStart').value, end = $('#svEnd').value;
  if (!$('#svType').value || !start || !end){ alert('اختار القسم والتاريخ'); return; }
  const res = await fetch(`/api/section_view?${new URLSearchParams({logbook_type_id: $('#svType').value, start, end})}`);
  const d = await readJSON(res);
  if (!res.ok){ alert(d.error || 'حدث خطأ'); return; }
  svData = d;
  renderSectionView(d);
}

let svData = null;  // what's on screen, for "حفظ كسجل جديد"
const svWeekendPick = ['general', 'admin'].includes(window.ME.role);  // Fri/Sat dropdowns in the view
// Saving as a new sheet: only when no sheet covers any of these days (one day in two sheets would count twice).
// العامل: only for الفترة الأولى / التانية (anything else is just to look at).
// Saving from here: only on a set period (2-week: الأولى / التانية; monthly: التانية = the whole month), for everyone.
const svEditable = d => can('enter') && !d.sheets.length && d.employees.length > 0 &&
  isSetPeriod(d.type_id, d.start, d.end) && !monthlyFirstHalf(d.type_id, d.end);
// a monthly section's sheet ending where الفترة الأولى ends (they're paid in التانية only)
const monthlyFirstHalf = (typeId, end) => svKind(typeId) === 'monthly' && Object.values(MONTH_PERIODS).some(m => m.p1_end === end);

function renderSectionView(d){
  const f = iso => fmtDMY(new Date(iso + 'T00:00:00'));
  $('#svInfo').innerHTML = `<b>${esc(d.section)}</b> - من ${f(d.start)} إلى ${f(d.end)}. ` + (d.sheets.length
    ? 'السجلات اللي بتغطي الفترة دي: ' + d.sheets.map(p => `${f(p.start_date)} - ${f(p.end_date)}${p.title ? ' ' + esc(p.title) : ''} (${esc(p.status_label)})`).join('، ')
    : (window.ME.role === 'accountant' ? '<b>مفيش سجل معتمد للأيام دي.</b>'
                                        : '<b>مفيش سجل للأيام دي لسه</b> - المعروض متحفظ في البرنامج.')) +
    (d.hidden_present ? `<br>${d.hidden_present} يوم ظاهرين فاضيين: مبصمش فيهم ومحدش سجّل سبب، والسجل مكتوب فيه "حضور".` : '') +
    (svEditable(d) ? '<br>تقدر تكتب السهر والخصم والحافز والمواصلات والملاحظات هنا، وبعدين "حفظ كسجل جديد" تحت.'
     : can('enter') && d.sheets.length ? '<br>مينفعش تحفظ الفترة دي كسجل جديد: في سجل محفوظ بيغطي أيام منها - افتحه من القائمة فوق، أو اختار أيام مفيهاش سجل.'
     : can('enter') && monthlyFirstHalf(d.type_id, d.end) ? '<br>للمراجعة بس: الأقسام الشهرية بتتقبض في الفترة التانية بس - مينفعش سجل ليها للفترة الأولى. اختار "الفترة التانية" (الشهر كله).'
     : can('enter') && d.employees.length ? `<br>للمراجعة بس. عشان تحفظ سجل جديد اختار الشهر و${svKind(d.type_id) === 'monthly' ? '"الفترة التانية"' : '"الفترة الأولى" أو "الفترة التانية"'}.` : '');
  const edit = svEditable(d);
  $('#svSaveBar').classList.toggle('hidden', !edit);
  $('#svSaveStatus').textContent = '';
  $('#svLegend').classList.toggle('hidden', !Object.keys(d.flags).length);
  const days = buildDayList(d.start, d.end);
  const blocks = splitIntoBlocks(days);
  const grid = $('#svGrid');
  grid.innerHTML = '';
  blocks.forEach((blockDays, bi) => {
    const table = document.createElement('table');
    table.className = 'attn-block';
    const cols = 2 + blockDays.length * 2;
    if (blocks.length > 1){
      table.insertAdjacentHTML('beforeend', `<tr><th class="block-caption" colspan="${cols}">الجزء ${BLOCK_ORDINALS[bi] || bi + 1} : من ${f(blockDays[0].iso)} إلى ${f(blockDays[blockDays.length - 1].iso)}</th></tr>`);
    }
    const wk = day => WEEKEND_DOW.includes(day.dow) ? ' class="weekend-col"' : '';
    table.insertAdjacentHTML('beforeend', '<tr><th class="name-col">م</th><th class="name-col">الاسم</th>' +
      blockDays.map(day => `<th colspan="2"${wk(day)}>${day.label}</th>`).join('') + '</tr>');
    table.insertAdjacentHTML('beforeend', '<tr><th class="name-col"></th><th class="name-col"></th>' +
      blockDays.map(day => `<th colspan="2"${wk(day)}>${f(day.iso)}</th>`).join('') + '</tr>');
    table.insertAdjacentHTML('beforeend', '<tr><th class="name-col"></th><th class="name-col"></th>' +
      blockDays.map(day => `<th${wk(day)}>حضور</th><th${wk(day)}>سهر</th>`).join('') + '</tr>');
    d.employees.forEach((e, i) => {
      const cells = d.cells[e.id] || {}, flags = d.flags[e.id] || {};
      let html = `<tr><td>${i + 1}</td><td class="name-cell">${esc(e.name)}</td>`;
      blockDays.forEach(day => {
        const c = cells[day.iso], code = flags[day.iso];
        const cls = ['sv-st'];
        if (WEEKEND_DOW.includes(day.dow)) cls.push('weekend-col');
        if (code) cls.push('scan-' + code);
        if (c && c.from === 'saved') cls.push('sv-saved');
        const title = [c && c.from === 'saved' ? 'متحفظ في البرنامج - لسه مفيش سجل' : '', code ? SCAN_LABELS[code] : ''].filter(Boolean).join(' - ');
        const sahar = c && c.sahar != null ? c.sahar : '';
        const cur = c ? c.status : '';
        // Fri/Sat: مشرف عام / مدير can set اضافى / سفر / مأمورية even with no fingerprint
        const pick = edit && svWeekendPick && WEEKEND_DOW.includes(day.dow);
        const opts = e.works_weekends ? window.WEEKEND_WORKER_STATUSES : window.WEEKEND_STATUSES;
        const cellHtml = !pick ? esc(cur)
          : `<select class="status-select sv-wk" data-emp-id="${e.id}" data-date="${day.iso}"><option value="">—</option>` +
            [...new Set(cur && !opts.includes(cur) ? [cur, ...opts] : opts)].map(o => `<option${o === cur ? ' selected' : ''}>${esc(o)}</option>`).join('') +
            '</select>';
        html += `<td class="${cls.join(' ')}"${title ? ` title="${esc(title)}"` : ''}>${cellHtml}</td>` +
          `<td class="sv-h${WEEKEND_DOW.includes(day.dow) ? ' weekend-col' : ''}">` +
          (edit ? `<input type="number" min="0" max="24" step="0.5" class="hours-input sv-sahar" data-emp-id="${e.id}" data-date="${day.iso}" value="${sahar}">` : sahar) +
          '</td>';
      });
      table.insertAdjacentHTML('beforeend', html + '</tr>');
    });
    grid.appendChild(table);
  });
  if (!d.employees.length) grid.innerHTML = '<p class="hint">مفيش موظفين في القسم ده</p>';

  const ex = $('#svExtra');
  ex.innerHTML = '';
  if (!d.employees.length) return;
  const t = document.createElement('table');
  t.className = 'attn-block extra-block';
  t.innerHTML = `<tr><th class="block-caption" colspan="6">بيانات إضافية${d.sheets.length > 1 ? ' (مجموع السجلات اللي في الفترة)' : ''}</th></tr>` +
    '<tr><th>م</th><th>الاسم</th><th>خصم</th><th>حافز</th><th>مواصلات</th><th>ملاحظات</th></tr>' +
    d.employees.map((e, i) => {
      const x = d.extra[e.id] || {};
      const n = v => v ? v : '';
      if (edit){
        const num = k => `<input type="number" min="0" step="0.5" class="sv-num sv-${k}" data-emp-id="${e.id}" value="${n(x[k])}">`;
        return `<tr><td>${i + 1}</td><td class="name-cell">${esc(e.name)}</td><td>${num('khasm')}</td><td>${num('hafez')}</td>` +
          `<td>${num('transport')}</td><td><input type="text" class="sv-notes" data-emp-id="${e.id}" value="${esc(x.notes || '')}"></td></tr>`;
      }
      return `<tr><td>${i + 1}</td><td class="name-cell">${esc(e.name)}</td><td>${n(x.khasm)}</td><td>${n(x.hafez)}</td>` +
        `<td>${n(x.transport)}</td><td>${esc(x.notes || '')}</td></tr>`;
    }).join('');
  ex.appendChild(t);
}

$('#svSaveBtn').addEventListener('click', async () => {
  const d = svData;
  if (!d || !svEditable(d)) return;
  const num = v => v === '' ? null : Number(v);
  const days = buildDayList(d.start, d.end);
  const attendance = [];
  for (const e of d.employees){
    for (const day of days){
      const inp = document.querySelector(`#svGrid input.sv-sahar[data-emp-id="${e.id}"][data-date="${day.iso}"]`);
      const c = (d.cells[e.id] || {})[day.iso];
      const wk = document.querySelector(`#svGrid select.sv-wk[data-emp-id="${e.id}"][data-date="${day.iso}"]`);
      const entry = {employee_id: e.id, date: day.iso, sahar_hours: inp ? num(inp.value) : null};
      if (!IS_WORKER) entry.status = wk ? wk.value : (c ? c.status : '');  // the worker's sheet takes حالة from what's saved
      attendance.push(entry);
    }
  }
  const val = (cls, id) => document.querySelector(`#svExtra .${cls}[data-emp-id="${id}"]`).value;
  const extra = d.employees.map(e => ({employee_id: e.id, khasm: num(val('sv-khasm', e.id)), hafez: num(val('sv-hafez', e.id)),
                                       transport: num(val('sv-transport', e.id)), notes: val('sv-notes', e.id)}));
  const f = iso => fmtDMY(new Date(iso + 'T00:00:00'));
  if (!confirm(`حفظ ${d.section} من ${f(d.start)} إلى ${f(d.end)} كسجل جديد؟`)) return;
  const btn = $('#svSaveBtn');
  btn.disabled = true;
  $('#svSaveStatus').textContent = 'جارٍ الحفظ...';
  try {
    const {ok, data} = await sendJSON('/api/sheets', 'POST', {
      logbook_type_id: d.type_id,  // the section shown, even if the picker was changed since
      from_view: true,  // the server checks it's a set period
      start_date: d.start, end_date: d.end, title: $('#svTitle').value.trim(), mode: 'new', attendance, extra});
    if (!ok){ $('#svSaveStatus').textContent = ''; return; }
    $('#svTitle').value = '';
    loadTodo();
    await loadSectionView();  // now shows the new sheet (and stops offering to save it again)
    alert('اتحفظ سجل جديد ✓ - تلاقيه في القائمة فوق');
  } finally {
    btn.disabled = false;
  }
});

// ---------- one person, day by day ----------
let fpPersonId = null;

async function fillFpPicker(){
  const sel = $('#fpPickEmp');
  if (sel.options.length > 1) return;
  const lists = await Promise.all(logbookTypes.map(t =>
    fetch(`/api/logbook_types/${t.id}/employees`).then(r => r.ok ? r.json() : []).then(emps => ({t, emps}))));
  lists.forEach(({t, emps}) => {
    if (!emps.length) return;
    const g = Object.assign(document.createElement('optgroup'), {label: t.name});
    emps.forEach(e => g.appendChild(Object.assign(document.createElement('option'), {value: e.id, textContent: e.name})));
    sel.appendChild(g);
  });
}

$('#fpPickBtn').addEventListener('click', () => {
  const sel = $('#fpPickEmp');
  if (!sel.value){ alert('اختار الموظف الأول'); return; }
  openFpPerson(Number(sel.value), sel.selectedOptions[0].textContent,
               $('#scanReviewStart').value, $('#scanReviewEnd').value);
});
$('#fpPickEmp').addEventListener('change', () => { if ($('#fpPickEmp').value) $('#fpPickBtn').click(); });

function openFpPerson(empId, name, start, end){
  fpPersonId = empId;
  $('#fpPersonName').textContent = `البصمة يوم بيوم - ${name}`;
  if (start && end){ $('#fpPersonStart').value = start; $('#fpPersonEnd').value = end; }
  else setQuickRange('fpPerson', 'month');
  $('#fpPersonModal').classList.remove('hidden');
  loadFpPerson();
}

$('#fpPersonCloseBtn').addEventListener('click', () => $('#fpPersonModal').classList.add('hidden'));
$('#fpPersonModal').addEventListener('click', e => { if (e.target.id === 'fpPersonModal') $('#fpPersonModal').classList.add('hidden'); });
$('#fpPersonRefreshBtn').addEventListener('click', loadFpPerson);

async function loadFpPerson(){
  const start = $('#fpPersonStart').value, end = $('#fpPersonEnd').value;
  if (!fpPersonId || !start || !end) return;
  const res = await fetch(`/api/fingerprint_report?${new URLSearchParams({start, end, employee_id: fpPersonId})}`);
  const d = await readJSON(res);
  if (!res.ok){ alert(d.error || 'حدث خطأ'); return; }
  const e = d.employees[0];
  const c = e.counts;
  const chip = (code, text) => `<span class="scan-chip ${FP_CHIP[code] || ''}">${esc(text)}</span>`;
  $('#fpPersonInfo').innerHTML = (e.note ? `<b class="bad-text">${esc(e.note)}</b> ` : '') +
    chip('present', `حضر: ${c.present}`) + chip('late', `متأخر: ${c.late}` + (c.late ? ` (${e.late_minutes} د)` : '')) +
    chip('out_only', `انصراف بس: ${c.out_only}`) + chip('no_scan', `مبصمش: ${c.no_scan}`) +
    (c.excused ? chip('excused', `مبصمش - مكتوب له: ${c.excused}`) : '') +
    (c.off_day ? chip('off_day', `بصم يوم أجازة: ${c.off_day}`) : '') +
    (c.override ? chip('override', `مؤكد يدوياً: ${c.override}`) : '');
  const table = $('#fpPersonTable');
  table.innerHTML = '<thead><tr><th>التاريخ</th><th>اليوم</th><th>كل البصمات</th><th>حضور</th><th>انصراف</th><th>النتيجة</th><th>المكتوب في السجل</th></tr></thead>';
  const tbody = document.createElement('tbody');
  e.days.forEach(x => {
    const dt = new Date(x.date + 'T00:00:00');
    const tr = document.createElement('tr');
    tr.className = 'fp-' + x.code;
    const times = (x.times || []).map(t => `<span class="fp-t-${t.kind}" title="${t.kind === 'in' ? 'حضور' : 'انصراف'}">${esc(t.time)}${t.kind === 'in' ? '↓' : '↑'}</span>`).join('');
    const label = x.code === 'late' ? `متأخر ${x.late_min} د` : x.code === 'excused' ? 'مبصمش - مكتوب له' : d.labels[x.code];
    const result = (x.code === 'off' || x.code === 'no_data') ? esc(label) : chip(x.code, label);
    tr.innerHTML = `<td>${fmtDMY(dt)}</td><td>${ARABIC_DAYS_JS[dt.getDay()]}</td><td><span class="fp-times">${times}</span></td>` +
      `<td dir="ltr">${esc(x.in || '')}</td><td dir="ltr">${esc(x.out || '')}</td><td>${result}</td>` +
      `<td>${esc(x.written || '')}${x.override_reason ? ` <span class="hint">(مؤكد: ${esc(x.override_reason)})</span>` : ''}</td>`;
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
}

async function loadDeviceUnlinked(){
  const card = $('#deviceUnlinkedCard');
  const res = await fetch('/api/device/unlinked');
  if (!res.ok){ card.classList.add('hidden'); return; }
  const d = await res.json();
  card.classList.toggle('hidden', !d.users.length);
  if (!d.users.length) return;
  const confText = {exact: '✓ مطابق', likely: '؟ متشابه - راجعه', none: '✗ اختار الموظف'};
  const table = $('#deviceUnlinkedTable');
  table.innerHTML = '<thead><tr><th>الاسم على الجهاز</th><th>رقمه على الجهاز</th><th>عدد البصمات</th><th>آخر بصمة</th><th>الموظف في البرنامج</th><th></th></tr></thead>';
  const tbody = document.createElement('tbody');
  d.users.forEach(u => {
    const tr = document.createElement('tr');
    const sel = document.createElement('select');
    sel.className = 'device-link-select';
    sel.dataset.key = u.key;
    sel.appendChild(Object.assign(document.createElement('option'), {value: '', textContent: '— لسه (سيبه للمرة الجاية) —'}));
    sel.appendChild(Object.assign(document.createElement('option'), {value: 'none', textContent: '✗ مش موظف عندنا (تجاهل)'}));
    d.employees.forEach(e => sel.appendChild(Object.assign(document.createElement('option'),
      {value: e.id, textContent: `${e.name} - ${e.type_name}` + (e.linked ? ' (مربوط باسم تاني)' : '')})));
    if (u.employee_id) sel.value = u.employee_id;
    tr.innerHTML = `<td>${esc(u.name || '(من غير اسم)')}</td><td dir="ltr">${esc(u.pin)}</td><td>${u.punches}</td>` +
      `<td>${esc(u.last_date || '')}</td><td></td><td class="conf-${u.confidence}">${confText[u.confidence] || ''}</td>`;
    tr.children[4].appendChild(sel);
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
}

$('#deviceLinkBtn').addEventListener('click', async () => {
  const links = {};
  $all('.device-link-select').forEach(sel => {
    if (sel.value === 'none') links[sel.dataset.key] = null;
    else if (sel.value) links[sel.dataset.key] = Number(sel.value);
  });
  if (!Object.keys(links).length){ alert('اختار الموظف لاسم واحد على الأقل'); return; }
  const {ok, data} = await sendJSON('/api/device/link', 'POST', {links});
  if (!ok) return;
  $('#devicePullMsg').textContent = `اتربط ${data.linked} اسم ✓` + (data.added_scans ? ` - ${data.added_scans} بصمة اتضافت للمراجعة` : '');
  loadDeviceUnlinked();
  loadDeviceStatus();
  if ($('#fpReportTable').innerHTML) loadFpReport();
});

// ---------- فترات الشهور (set by the مشرف / مدير) ----------
const fmtD = iso => fmtDMY(new Date(iso + 'T00:00:00'));
function renderMonthPeriods(){
  const t = $('#mpTable');
  if (!t) return;
  const rows = Object.values(MONTH_PERIODS).sort((a, b) => b.month.localeCompare(a.month));
  t.innerHTML = '<thead><tr><th>الشهر</th><th>الفترة الأولى</th><th>الفترة التانية</th><th>الشهري</th><th>اتحدد بواسطة</th><th></th></tr></thead>' +
    '<tbody>' + (rows.length ? rows.map(m =>
      `<tr><td><b>${m.month}</b></td><td>${fmtD(m.p1_start)} - ${fmtD(m.p1_end)}</td><td>${fmtD(m.p2_start)} - ${fmtD(m.p2_end)}</td>` +
      `<td>${fmtD(m.p1_start)} - ${fmtD(m.p2_end)}</td><td class="hint">${esc(m.set_by || '')}</td>` +
      `<td><button type="button" data-mp-edit="${m.month}">تعديل</button> <button type="button" class="danger" data-mp-del="${m.month}">مسح</button></td></tr>`).join('')
      : '<tr><td colspan="6" class="hint">لسه مفيش شهور متحددة</td></tr>') + '</tbody>';
}
function mpFill(month){
  $('#mpMonth').value = month;
  const m = MONTH_PERIODS[month];
  if (m){
    $('#mpP1Start').value = m.p1_start; $('#mpP1End').value = m.p1_end; $('#mpP2End').value = m.p2_end;
  } else {  // suggestion: right after the month before, else 1-14 / 15-end
    const [y, mo] = month.split('-').map(Number);
    const prev = MONTH_PERIODS[`${mo === 1 ? y - 1 : y}-${pad(mo === 1 ? 12 : mo - 1)}`];
    const iso = d => isoOf(new Date(y, mo - 1, d));
    $('#mpP1Start').value = prev ? addDays(prev.p2_end, 1) : iso(1);
    $('#mpP1End').value = addDays($('#mpP1Start').value, 13);
    $('#mpP2End').value = prev ? addDays(prev.p2_end, new Date(y, mo, 0).getDate()) : iso(new Date(y, mo, 0).getDate());
  }
  mpHint();
}
function mpHint(){
  const e1 = $('#mpP1End').value;
  $('#mpP2Start').textContent = e1 ? fmtD(addDays(e1, 1)) : '-';
}
if ($('#mpMonth')){
  $('#mpMonth').addEventListener('change', () => { if ($('#mpMonth').value) mpFill($('#mpMonth').value); });
  $('#mpP1End').addEventListener('change', mpHint);
  $('#mpSaveBtn').addEventListener('click', async () => {
    const month = $('#mpMonth').value;
    if (!month){ alert('اختار الشهر'); return; }
    const {ok, data} = await sendJSON(`/api/month_periods/${month}`, 'PUT',
      {p1_start: $('#mpP1Start').value, p1_end: $('#mpP1End').value, p2_end: $('#mpP2End').value});
    if (!ok) return;
    MONTH_PERIODS = Object.fromEntries(data.map(m => [m.month, m]));
    renderMonthPeriods();
    loadTodo();  // the list groups by these periods
    $('#mpMsg').textContent = `اتحفظ شهر ${month} ✓`;
  });
  $('#mpTable').addEventListener('click', async e => {
    const ed = e.target.closest('[data-mp-edit]'), del = e.target.closest('[data-mp-del]');
    if (ed) mpFill(ed.dataset.mpEdit);
    if (del && confirm(`مسح فترات شهر ${del.dataset.mpDel}؟ (السجلات المحفوظة مش بتتأثر)`)){
      const {ok} = await sendJSON(`/api/month_periods/${del.dataset.mpDel}`, 'DELETE', {});
      if (ok){ delete MONTH_PERIODS[del.dataset.mpDel]; renderMonthPeriods(); loadTodo(); }
    }
  });
  mpFill(thisMonth());
}

// Month + period buttons on the single-range screens (تقرير البصمة, عرض قسم).
$all('.mp-pick').forEach(box => {
  const month = box.querySelector('input[type=month]');
  month.value = thisMonth();
  box.addEventListener('click', e => {
    const b = e.target.closest('button[data-mp]');
    if (!b) return;
    const target = box.dataset.target;
    // a monthly section has no half-month sheet: its "التانية" is the whole month (like the forms)
    const which = target === 'sv' && b.dataset.mp === 'second' && svKind($('#svType').value) === 'monthly' ? 'month' : b.dataset.mp;
    const r = monthRange(month.value, which);
    if (!r) return;
    $(`#${target}Start`).value = r[0];
    $(`#${target}End`).value = r[1];
    if (target === 'fpReport') loadFpReport(); else if (target === 'sv') loadSectionView();
  });
});

// the worker only uses the set periods: the dates come from the period buttons
if (IS_WORKER) ['#bulkBiStart', '#bulkMoStart', '#bulkEnd'].forEach(sel => { const el = $(sel); if (el){ el.readOnly = true; el.title = 'من "فترات الشهور" - اختار الشهر والفترة'; } });
loadMonthPeriods();

// ---------- quick date ranges (week = Saturday to Friday) ----------
function quickRange(kind){
  const now = new Date();
  const day = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (kind === 'today') return [day, day];
  if (kind === 'yesterday'){ const y = new Date(day.getTime() - 86400000); return [y, y]; }
  if (kind === 'week'){
    const back = (day.getDay() + 1) % 7;  // days since Saturday
    return [new Date(day.getTime() - back * 86400000), day];
  }
  if (kind === 'month') return [new Date(day.getFullYear(), day.getMonth(), 1), day];
  return [new Date(day.getFullYear(), day.getMonth() - 1, 1), new Date(day.getFullYear(), day.getMonth(), 0)];
}

function setQuickRange(target, kind){
  const [a, b] = quickRange(kind);
  $(`#${target}Start`).value = isoOf(a);
  $(`#${target}End`).value = isoOf(b);
}

$all('.quick-dates').forEach(box => box.addEventListener('click', e => {
  const btn = e.target.closest('button[data-range]');
  if (!btn) return;
  setQuickRange(box.dataset.target, btn.dataset.range);
  if (box.dataset.target === 'fpReport') loadFpReport();
  else if (box.dataset.target === 'fpPerson') loadFpPerson();
  else if (box.dataset.target === 'bus') loadBusReport();
  else if (box.dataset.target === 'sv') loadSectionView();
  else loadScanReview();
}));

// ---------- fingerprint report ----------
function fillFpReportType(){
  const sel = $('#fpReportType');
  const current = sel.value;
  sel.innerHTML = '<option value="">كل الأقسام</option>';
  logbookTypes.forEach(t => sel.appendChild(Object.assign(document.createElement('option'), {value: t.id, textContent: t.name})));
  sel.value = current;
}

$('#fpReportBtn').addEventListener('click', loadFpReport);
$('#fpReportType').addEventListener('change', loadFpReport);

const FP_CHIP = {present: 'scan-ok', late: 'scan-partial', out_only: 'scan-partial', no_scan: 'scan-no_scan',
                 excused: 'scan-override', override: 'scan-override', off_day: 'scan-contradiction'};

// The report + "يتسجل" (what goes into the sheet). fpRs: the /api/resolve rows
// (مشرف / مدير only), keyed employee|date.
let fpData = null, fpFilter = 'all', fpRs = null;
const FP_NOSCAN = new Set(['no_scan', 'excused']);

$all('.fp-f').forEach(b => b.addEventListener('click', () => {
  fpFilter = b.dataset.f;
  $all('.fp-f').forEach(x => x.classList.toggle('active', x === b));
  renderFpReport(fpData);
}));

// Only the newest load counts: a click while one is loading cancels it (the server
// doesn't keep working through a queue of answers nobody will look at).
let fpLoad = null;
async function loadFpReport(){
  const start = $('#fpReportStart').value, end = $('#fpReportEnd').value;
  if (!start || !end){ alert('اختر التاريخ'); return; }
  const params = new URLSearchParams({start, end, with_resolve: '1'});
  if ($('#fpReportType').value) params.set('logbook_type_id', $('#fpReportType').value);
  if (fpLoad) fpLoad.abort();
  const mine = fpLoad = new AbortController();
  $('#fpReportInfo').innerHTML = '<b>جارٍ التحميل...</b>';
  let res, d;
  try {
    res = await fetch(`/api/fingerprint_report?${params}`, {signal: mine.signal});
    d = await readJSON(res);
  } catch (e){
    if (e.name === 'AbortError') return;  // a newer click took over
    $('#fpReportInfo').textContent = 'مقدرتش أوصل للسيرفر - جرّب تاني';
    return;
  }
  if (mine !== fpLoad) return;  // a newer load started meanwhile
  fpLoad = null;
  if (!res.ok){ $('#fpReportInfo').textContent = ''; alert(d.error || 'حدث خطأ'); return; }
  fpRs = null;
  if (d.resolve){
    const r = d.resolve;
    delete d.resolve;
    r.rows.forEach(x => { x.value = x.suggested; });
    fpRs = {list: r.rows, byKey: Object.fromEntries(r.rows.map(x => [`${x.employee_id}|${x.date}`, x]))};
  }
  fpData = d;
  $('#fpSaveMsg').textContent = '';
  renderFpReport(d);
}

// a change to save: a new / different status, or "—" on a day that has one (= undo)
function rsChanged(r){ return !r.locked && (r.value || '') !== (r.written || ''); }
function rsUndo(r){ return rsChanged(r) && !r.value; }
function rsNeeds(r){ return !r.locked && FP_NOSCAN.has(r.code) && !r.value; }
// مبصمش and no reason saved yet (what's saved - picking a reason doesn't hide the row before "حفظ")
function fpUnresolved(e, x){
  if (!FP_NOSCAN.has(x.code)) return false;
  const r = fpRs && fpRs.byKey[`${e.id}|${x.date}`];
  return !((r ? r.written : x.written) || '');
}

function renderFpReport(d){
  if (!d) return;
  const single = d.start === d.end;
  const info = [];
  if (!d.covered_days) info.push(`<b class="bad-text">⚠ مفيش بيانات من جهاز البصمة للأيام دي خالص</b> - اسحب من الجهاز الأول.`);
  else if (d.not_covered_ranges.length) info.push(`<b class="bad-text">⚠ مفيش بيانات من الجهاز لأيام: ${fmtRanges(d.not_covered_ranges)}</b> (مش محسوبة).`);
  info.push(d.last_sync_at ? `آخر سحب من الجهاز: ${esc(d.last_sync_at)}${d.last_sync_ok ? ' ✓' : ' ✗ (فشل)'}` : 'لسه محصلش سحب من الجهاز.');
  info.push(d.late_rule ? `التأخير: بعد ${esc(d.late_rule.start)} + ${d.late_rule.grace} دقيقة سماح.` : 'حساب التأخير مش متفعل (المدير يحدد ميعاد بداية الشغل من الإعدادات).');
  $('#fpReportInfo').innerHTML = info.join('<br>');

  // filter counts
  const pairs = [];
  d.employees.forEach(e => (e.days || []).forEach(x => pairs.push([e, x])));
  const need = fpRs ? fpRs.list.filter(rsNeeds).length : 0;
  const counts = {all: d.employees.length, noscan: pairs.filter(([, x]) => FP_NOSCAN.has(x.code)).length,
                  unresolved: pairs.filter(([e, x]) => fpUnresolved(e, x)).length,
                  late: pairs.filter(([, x]) => x.code === 'late').length};
  $all('.fp-f').forEach(b => {
    b.querySelector('span').textContent = `(${counts[b.dataset.f]})`;
  });

  const table = $('#fpReportTable');
  const tbody = document.createElement('tbody');
  const chip = (code, text) => `<span class="scan-chip ${FP_CHIP[code] || ''}">${esc(text || d.labels[code])}</span>`;
  const f = iso => fmtDMY(new Date(iso + 'T00:00:00'));
  const dayMode = single || fpFilter !== 'all';

  if (!dayMode){  // week / month, الكل: one row per person with totals
    table.innerHTML = '<thead><tr><th>الاسم</th><th>القسم</th><th>حضر</th><th>متأخر</th><th>انصراف بس</th><th>مبصمش</th>' +
      '<th>مبصمش - مكتوب له</th><th>بصم يوم أجازة</th><th>أيام مبصمش</th></tr></thead>';
    d.employees.forEach(e => {
      const tr = document.createElement('tr');
      tr.title = 'دبل كليك: البصمة يوم بيوم';
      tr.addEventListener('dblclick', () => openFpPerson(e.id, e.name, d.start, d.end));
      const head = `<td>${esc(e.name)}</td><td class="hint">${esc(e.type_name)}</td>`;
      if (e.skipped){
        tr.innerHTML = head + `<td colspan="7" class="hint">${esc(e.skipped)}</td>`;
      } else {
        const c = e.counts;
        const missing = e.days.filter(x => x.code === 'no_scan').map(x => f(x.date)).join('، ');
        const cell = (n, code) => `<td>${n ? chip(code, String(n)) : '0'}</td>`;
        tr.innerHTML = head + cell(c.present, 'present') +
          `<td>${c.late ? chip('late', `${c.late} (${e.late_minutes} د)`) : '0'}</td>` +
          cell(c.out_only, 'out_only') + cell(c.no_scan, 'no_scan') + cell(c.excused, 'excused') + cell(c.off_day, 'off_day') +
          `<td class="hint">${missing}</td>`;
      }
      tbody.appendChild(tr);
    });
    if (!d.employees.length) tbody.innerHTML = '<tr><td class="hint">مفيش موظفين</td></tr>';
    table.appendChild(tbody);
    updateFpSave();
    return;
  }

  // one day, or a filter: one row per person per day, with "يتسجل"
  const withRs = !!fpRs;
  table.innerHTML = '<thead><tr><th>الاسم</th><th>القسم</th>' + (single ? '' : '<th>التاريخ</th><th>اليوم</th>') +
    '<th>البصمة</th><th>حضور</th><th>انصراف</th><th>المكتوب في السجل</th>' + (withRs ? '<th>يتسجل</th>' : '') + '</tr></thead>';
  const cols = (single ? 6 : 8) + (withRs ? 1 : 0);
  let list;
  if (fpFilter === 'all'){  // (one day) everyone, including who has no row that day
    list = d.employees.map(e => [e, (e.days || [])[0] || null]);
  } else {
    list = pairs.filter(([e, x]) => fpFilter === 'noscan' ? FP_NOSCAN.has(x.code)
                                    : fpFilter === 'unresolved' ? fpUnresolved(e, x) : x.code === 'late');
    const key = ([e, x]) => fpRs && fpRs.byKey[`${e.id}|${x.date}`];
    const needs = pr => Number(!!(key(pr) && rsNeeds(key(pr))));
    list.sort((p1, p2) => (needs(p2) - needs(p1)) || p1[1].date.localeCompare(p2[1].date));
  }
  list.forEach(([e, x]) => {
    const tr = document.createElement('tr');
    tr.title = 'دبل كليك: البصمة يوم بيوم';
    tr.addEventListener('dblclick', e2 => { if (!e2.target.closest('select')) openFpPerson(e.id, e.name, d.start, d.end); });
    const head = `<td>${esc(e.name)}</td><td class="hint">${esc(e.type_name)}</td>`;
    // a Friday/Saturday with no fingerprint: still listed with "يتسجل" (worked, forgot to scan)
    const rsOff = !e.skipped && !x && fpRs && fpRs.byKey[`${e.id}|${d.start}`];
    if (rsOff) x = {date: d.start, code: 'off', written: rsOff.written};
    if (e.skipped || !x){
      tr.innerHTML = head + `<td colspan="${cols - 2}" class="hint">${esc(e.skipped || (d.covered_days ? 'يوم أجازة' : 'مفيش بيانات'))}</td>`;
      tbody.appendChild(tr);
      return;
    }
    const dt = new Date(x.date + 'T00:00:00');
    const label = x.code === 'late' ? `متأخر ${x.late_min} دقيقة` : x.code === 'excused' ? 'مبصمش' : null;
    tr.innerHTML = head + (single ? '' : `<td>${fmtDMY(dt)}</td><td>${ARABIC_DAYS_JS[dt.getDay()]}</td>`) +
      `<td>${chip(x.code, label)}</td><td class="rs-time">${esc(x.in || '')}</td><td class="rs-time">${esc(x.out || '')}</td>` +
      `<td>${esc(x.written || '—')}${x.override_reason ? ` <span class="hint">(مؤكد: ${esc(x.override_reason)})</span>` : ''}` +
      `<span class="rs-pending"></span></td>` + (withRs ? '<td></td>' : '');
    const r = withRs && fpRs.byKey[`${e.id}|${x.date}`];
    if (r && r.pending) tr.querySelector('.rs-pending').innerHTML = ' <span class="hint" title="متحفظ في البرنامج - هيتكتب في السجل أول ما سجل الأيام دي يتعمل">(محفوظ - لسه مفيش سجل)</span>';
    if (r){
      const paint = () => { tr.className = r.locked ? 'rs-locked' : rsUndo(r) ? 'rs-undo' : rsNeeds(r) ? 'rs-need' : rsChanged(r) ? 'rs-change' : ''; };
      const sel = document.createElement('select');
      sel.appendChild(Object.assign(document.createElement('option'), {value: '',
        textContent: r.written ? '— (تراجع: امسح اللي اتسجل)' : FP_NOSCAN.has(r.code) ? '— اختار السبب —' : '—'}));
      r.choices.forEach(c => sel.appendChild(Object.assign(document.createElement('option'), {value: c, textContent: c})));
      sel.value = r.value || '';
      if (r.locked){ sel.disabled = true; sel.title = r.locked; }
      sel.addEventListener('change', () => { r.value = sel.value; paint(); updateFpSave(); });
      tr.lastElementChild.appendChild(sel);
      paint();
    }
    tbody.appendChild(tr);
  });
  if (!list.length) tbody.innerHTML = `<tr><td colspan="${cols}" class="hint">${fpFilter === 'all' ? 'مفيش موظفين' : 'مفيش حد هنا ✓'}</td></tr>`;
  table.appendChild(tbody);
  updateFpSave();
}

// A sheet to revise on paper for the shown days, by section, with an empty column
// to write the reason by hand: مبصمش (all of them / only the ones with no reason yet) or everyone.
const FP_PRINT_TITLES = {noscan: 'اللي مبصموش', unresolved: 'اللي مبصموش ومن غير سبب', all: 'البصمة - الكل'};
$('#fpPrintBtn').addEventListener('click', () => {
  const d = fpData;
  if (!d){ alert('اضغط "عرض" الأول'); return; }
  const what = $('#fpPrintWhat').value;
  const f = iso => fmtDMY(new Date(iso + 'T00:00:00'));
  const rows = [];
  d.employees.forEach(e => (e.days || []).forEach(x => {
    const r = fpRs && fpRs.byKey[`${e.id}|${x.date}`];
    const written = (r ? r.written : x.written) || '';  // what's saved, not unsaved picks
    const noscan = FP_NOSCAN.has(x.code);
    if (what === 'noscan' && !noscan) return;
    if (what === 'unresolved' && !(noscan && !written)) return;
    const label = x.code === 'late' ? `متأخر ${x.late_min} د` : x.code === 'excused' ? 'مبصمش' : d.labels[x.code] || '';
    rows.push({name: e.name, section: e.type_name, date: x.date, written, label, inT: x.in || '', outT: x.out || ''});
  }));
  if (!rows.length){ alert(what === 'all' ? 'مفيش بيانات للأيام دي' : 'مفيش حد هنا ✓'); return; }
  rows.sort((a, b) => a.section.localeCompare(b.section, 'ar') || a.name.localeCompare(b.name, 'ar') || a.date.localeCompare(b.date));
  const all = what === 'all';
  const typeSel = $('#fpReportType');
  const section = typeSel.value ? typeSel.options[typeSel.selectedIndex].textContent : 'كل الأقسام';
  const period = d.start === d.end ? f(d.start) : `من ${f(d.start)} إلى ${f(d.end)}`;
  const people = new Set(rows.map(r => r.name + '|' + r.section)).size;
  const cols = all ? 10 : 7;
  let html = '', n = 0, last = null;
  rows.forEach(r => {
    if (r.section !== last){
      html += `<tr class="sec"><td colspan="${cols}">${esc(r.section)}</td></tr>`;
      last = r.section;
    }
    const dt = new Date(r.date + 'T00:00:00');
    html += `<tr><td>${++n}</td><td class="nm">${esc(r.name)}</td><td>${f(r.date)}</td><td>${ARABIC_DAYS_JS[dt.getDay()]}</td>` +
      (all ? `<td>${esc(r.label)}</td><td>${esc(r.inT)}</td><td>${esc(r.outT)}</td>` : '') +
      `<td>${esc(r.written)}</td><td class="blank"></td><td class="blank sm"></td></tr>`;
  });
  const doc = `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>${FP_PRINT_TITLES[what]} - ${esc(period)}</title><style>
    @page{size:A4;margin:12mm}
    body{font-family:Tahoma,Arial,sans-serif;font-size:12px;color:#000;margin:0}
    h2{margin:0 0 2px;font-size:16px} .sub{margin:0 0 8px;color:#333}
    table{width:100%;border-collapse:collapse} th,td{border:1px solid #444;padding:4px 6px;text-align:center}
    th{background:#e6e6e6} td.nm{text-align:right} td.blank{width:${all ? 20 : 28}%} td.blank.sm{width:${all ? 9 : 12}%}
    tr.sec td{background:#f2f2f2;font-weight:bold;text-align:right}
    tr{page-break-inside:avoid} thead{display:table-header-group}
    .foot{margin-top:18px;display:flex;justify-content:space-between}
  </style></head><body>
    <h2>شركة نموذجية - مراجعة ${FP_PRINT_TITLES[what]}</h2>
    <p class="sub">القسم: <b>${esc(section)}</b> &nbsp; | &nbsp; الفترة: <b>${esc(period)}</b> &nbsp; | &nbsp;
      ${rows.length} يوم - ${people} موظف &nbsp; | &nbsp; اتطبع: ${fmtDMY(new Date())}</p>
    <table><thead><tr><th>م</th><th>الاسم</th><th>التاريخ</th><th>اليوم</th>` +
      (all ? '<th>البصمة</th><th>حضور</th><th>انصراف</th>' : '') +
      `<th>المكتوب دلوقتي</th><th>السبب / ملاحظات</th><th>توقيع</th></tr></thead>
    <tbody>${html}</tbody></table>
    <div class="foot"><span>المراجع: ....................</span><span>التوقيع: ....................</span></div>
  </body></html>`;
  const frame = document.createElement('iframe');
  frame.style.cssText = 'position:fixed;width:0;height:0;border:0;left:-10px;top:-10px';
  document.body.appendChild(frame);
  frame.contentDocument.open(); frame.contentDocument.write(doc); frame.contentDocument.close();
  setTimeout(() => {
    frame.contentWindow.focus(); frame.contentWindow.print();
    setTimeout(() => frame.remove(), 60000);
  }, 300);
});

function updateFpSave(){
  const n = fpRs ? fpRs.list.filter(rsChanged).length : 0;
  const need = fpRs ? fpRs.list.filter(rsNeeds).length : 0;
  $('#fpSaveBtn').textContent = n ? `حفظ (${n})` : 'حفظ';
  $('#fpSaveBtn').disabled = !n;
  if (!$('#fpSaveMsg').dataset.done) $('#fpSaveMsg').textContent = need ? `لسه ${need} مبصموش ومحتاجين سبب (اختار "مبصمش")` : '';
}

$('#fpSaveBtn').addEventListener('click', async () => {
  const changes = fpRs ? fpRs.list.filter(rsChanged) : [];
  if (!changes.length) return;
  const undo = changes.filter(rsUndo).length;
  const noSheet = changes.filter(r => !r.period_id && !rsUndo(r)).length;
  const auto = changes.filter(r => !FP_NOSCAN.has(r.code) && !rsUndo(r)).length;
  if (!confirm(`هيتحفظ ${changes.length - undo} يوم` + (auto ? ` (منهم ${auto} حضور من البصمة)` : '') +
               (undo ? `\nوهيتمسح اللي اتسجل في ${undo} يوم (تراجع).` : '') +
               (noSheet ? `\n${noSheet} منهم ملهمش سجل لسه - هيتحفظوا في البرنامج ويتكتبوا في السجل أول ما يتعمل.` : '') +
               '\nتكمل؟')) return;
  const {ok, data} = await sendJSON('/api/resolve', 'POST', {
    entries: changes.map(r => ({employee_id: r.employee_id, date: r.date, status: r.value})),
  });
  if (!ok) return;
  await loadFpReport();
  $('#fpSaveMsg').textContent = (data.saved ? `اتحفظ ✓ ${data.saved} يوم` +
    (data.pending ? ` (${data.in_sheets} في السجلات، و ${data.pending} مستنيين السجل يتعمل)` : ' في السجلات') : '') +
    (data.undone ? `${data.saved ? ' - ' : ''}اتمسح ${data.undone} يوم ✓` : '');
  updateTodoCount();
});

// ---------- fold / unfold the cards of مراجعة البصمة (click the title) ----------
(function foldableScanCards(){
  const KEY = 'scanCardsFolded';
  let folded = {};
  try { folded = JSON.parse(localStorage.getItem(KEY) || '{}'); } catch (e) { folded = {}; }
  $all('#tab-scan > .card').forEach(card => {
    const h = card.querySelector(':scope > h3');
    if (!h) return;
    const body = document.createElement('div');
    body.className = 'card-body';
    while (h.nextSibling) body.appendChild(h.nextSibling);  // moving keeps every listener
    card.appendChild(body);
    h.classList.add('fold-title');
    h.title = 'اضغط للإخفاء / الإظهار';
    const key = h.textContent.trim();
    const set = closed => {
      card.classList.toggle('folded', closed);
      folded[key] = closed;
      try { localStorage.setItem(KEY, JSON.stringify(folded)); } catch (e) { /* private window etc. */ }
    };
    card.classList.toggle('folded', !!folded[key]);
    h.addEventListener('click', () => set(!card.classList.contains('folded')));
  });
})();

// ---------- init ----------
applyPermissions();
if (document.querySelector('.tab-btn.active.hidden')){
  const first = $all('.tab-btn').find(b => !b.classList.contains('hidden'));
  if (first) first.click();
}
loadTypes();
updateTodoCount();
setInterval(() => { if (!document.hidden) updateTodoCount().catch(() => {}); }, 60000);
