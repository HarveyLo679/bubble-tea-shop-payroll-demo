// 小工具：確認刪除、整天假切換、金額千分位、離開未存表單提醒
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-confirm]');
  if (el && !confirm(el.dataset.confirm)) {
    e.preventDefault();
    e.stopPropagation();
  }
});

// 「請整天」勾選後隱藏起訖時間
document.addEventListener('change', (e) => {
  if (e.target.matches('[data-toggle-target]')) {
    const box = document.querySelector(e.target.dataset.toggleTarget);
    if (box) box.style.display = e.target.checked ? 'none' : '';
  }
});

// 出勤表：兩頭班 —— 點一下長出第二段的時間欄位，再點一下收回去並清空。
// 收回去一定要清空：欄位只是被 CSS 藏起來，值還是會跟著表單送出去。
document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-split-toggle]');
  if (!btn) return;
  const tr = btn.closest('tr');
  if (!tr.classList.toggle('has2')) {
    tr.querySelectorAll('.seg2').forEach((input) => { input.value = ''; });
  }
});

// 表格搜尋
document.querySelectorAll('[data-filter]').forEach((input) => {
  input.addEventListener('input', () => {
    const q = input.value.trim().toLowerCase();
    document.querySelectorAll(input.dataset.filter + ' tbody tr').forEach((tr) => {
      tr.style.display = !q || tr.textContent.toLowerCase().includes(q) ? '' : 'none';
    });
  });
});

// 員工表單：切換正職/計時時，顯示對應欄位並即時估算約定薪資
function updateSalaryPreview() {
  const form = document.getElementById('employee-form');
  if (!form) return;
  const val = (n) => parseFloat((form.elements[n] || {}).value || 0) || 0;
  const type = (form.elements['employment_type'] || {}).value;

  document.querySelectorAll('[data-only]').forEach((el) => {
    el.style.display = el.dataset.only === type ? '' : 'none';
  });

  // 輪班津貼是固定給與，和其他三項一樣要進約定薪資；
  // 幹部評分獎金每月浮動，是變動薪資，不算在這裡。
  const extra = val('attendance_allowance') + val('overtime_allowance')
              + val('supervisor_allowance') + val('shift_allowance');
  const agreed = type === '正職'
    ? val('base_monthly') + extra
    : val('hourly_rate') * val('hours_per_day') * val('days_per_week') * 4 + extra;

  const out = document.getElementById('agreed-preview');
  if (out) out.textContent = Math.round(agreed).toLocaleString();
}
document.getElementById('employee-form')?.addEventListener('input', updateSalaryPreview);
document.getElementById('employee-form')?.addEventListener('change', updateSalaryPreview);
updateSalaryPreview();

// ── 排班表：選班別 → 點（或拖曳）格子 ──────────────────────────
// 拖曳是「從按下的那一格到目前這一格的矩形範圍」，不是逐格塗。
// 瀏覽器的 mousemove 是間隔取樣的，逐格塗會漏掉中間跳過的格子。
(() => {
  const form = document.getElementById('shift-form');
  const grid = document.getElementById('shift-grid');
  if (!form || !grid) return;

  const palette = [...document.querySelectorAll('.palette .sw')];
  const rows = [...grid.querySelectorAll('tbody tr')];
  const matrix = rows.map((tr) => [...tr.querySelectorAll('.pill')]);
  matrix.forEach((row, r) => row.forEach((b, c) => { b.dataset.r = r; b.dataset.c = c; }));

  const weekdays = [...grid.querySelectorAll('.wdh')].map((th) => th.dataset.weekday);
  const status = document.getElementById('shift-status');
  const hiddenOf = (b) => b.parentElement.querySelector('input[type=hidden]');

  let current = { shift: '', idx: -1 };
  let dirty = false;
  let anchor = null;
  let snapshot = null;

  // 班別名稱 → 時數，供右側合計即時更新
  const spans = {};
  palette.forEach((b) => {
    const m = (b.querySelector('small')?.textContent || '').match(/(\d+):(\d+).(\d+):(\d+)/);
    if (m) {
      let a = +m[1] * 60 + +m[2], z = +m[3] * 60 + +m[4];
      if (z < a) z += 1440;
      spans[b.dataset.shift] = (z - a) / 60;
    }
  });

  function markDirty() {
    dirty = true;
    if (status) { status.textContent = '有未儲存的變更（記得按儲存排班）'; status.className = 'warn-text'; }
  }

  function setCell(btn, shift, idx) {
    if (btn.disabled) return;
    hiddenOf(btn).value = shift;
    btn.textContent = shift;
    btn.className = 'pill' + (shift ? ' set sw' + (idx % 6) : '');
    btn.title = shift || '未排班';
  }

  // 兩頭班一格裡有兩段（10:00-14:00 17:00-22:00），兩段都要算。
  // 以前只抓前兩個時間，右側合計會少掉第二段 —— 存檔後重新載入才對得上，
  // 排班當下看到的數字是錯的。
  function hoursOf(v) {
    if (!v) return 0;
    if (spans[v] !== undefined) return spans[v];
    const t = [...String(v).matchAll(/(\d{1,2}):(\d{2})/g)]
      .map((m) => +m[1] * 60 + +m[2]);
    let sum = 0;
    for (let i = 0; i + 1 < t.length; i += 2) {
      let a = t[i], z = t[i + 1];
      if (z < a) z += 1440;                 // 跨午夜
      sum += z - a;
    }
    return sum / 60;
  }

  function retotal(r) {
    const sum = matrix[r].reduce((t, b) => t + hoursOf(hiddenOf(b).value), 0);
    const cell = rows[r].querySelector('.total');
    if (cell) cell.textContent = sum ? Math.round(sum * 10) / 10 : '';
  }

  function paintCells(list) {
    const touched = new Set();
    list.forEach((b) => {
      if (b.disabled) return;
      setCell(b, current.shift, current.idx);
      touched.add(+b.dataset.r);
    });
    touched.forEach(retotal);
    if (touched.size) markDirty();
  }

  function takeSnapshot() {
    return matrix.map((row) => row.map((b) => hiddenOf(b).value));
  }

  function restore(snap) {
    snap.forEach((row, r) => row.forEach((v, c) => {
      const b = matrix[r][c];
      if (hiddenOf(b).value === v) return;
      const sw = palette.find((x) => x.dataset.shift === v);
      setCell(b, v, sw ? +sw.dataset.idx : -1);
    }));
  }

  function paintRect(r0, c0, r1, c1) {
    const list = [];
    for (let r = Math.min(r0, r1); r <= Math.max(r0, r1); r++)
      for (let c = Math.min(c0, c1); c <= Math.max(c0, c1); c++) list.push(matrix[r][c]);
    paintCells(list);
  }

  palette.forEach((b) => b.addEventListener('click', () => {
    palette.forEach((x) => x.classList.remove('on'));
    b.classList.add('on');
    current = { shift: b.dataset.shift, idx: +b.dataset.idx };
  }));

  document.addEventListener('keydown', (e) => {
    if (e.target.matches('input,select,textarea')) return;
    const n = parseInt(e.key, 10);
    if (Number.isNaN(n) || n < 0 || n >= palette.length) return;
    palette[n].click();
  });

  grid.addEventListener('mousedown', (e) => {
    const pill = e.target.closest('.pill');
    if (!pill) return;                       // 姓名／日期／星期改由 click 處理
    e.preventDefault();
    anchor = { r: +pill.dataset.r, c: +pill.dataset.c };
    snapshot = takeSnapshot();
    paintRect(anchor.r, anchor.c, anchor.r, anchor.c);
  });

  grid.addEventListener('mouseover', (e) => {
    if (!anchor) return;
    const pill = e.target.closest('.pill');
    if (!pill) return;
    restore(snapshot);                       // 先還原，範圍縮小時才不會留下上一次的痕跡
    paintRect(anchor.r, anchor.c, +pill.dataset.r, +pill.dataset.c);
  });

  // 放開滑鼠的時候人不在格子上 → 當成取消，把這次塗的還原回去。
  // 按下去就改、移開也收不回來太容易誤觸了。
  document.addEventListener('mouseup', (e) => {
    if (anchor && snapshot && !e.target.closest?.('.pill')) {
      restore(snapshot);
      matrix.forEach((_row, r) => retotal(r));
    }
    anchor = null;
    snapshot = null;
  });

  // ── 整列／整欄／整週套用 ───────────────────────────────────
  // 這三個以前綁在 mousedown：手指按到員工姓名的瞬間，那個人整個月就被塗掉了，
  // 沒有確認、沒有復原，而且**不會在出勤表留下「手改」標記** —— 主管只會看到
  // 班別莫名其妙變了，完全查不出有人動過。改成放開滑鼠才算數，而且先問一聲。
  function bulk(label, list) {
    const cells = list.filter((b) => b && !b.disabled);
    if (!cells.length) return;
    const what = current.shift || '休（清除）';
    if (!confirm(`要把${label}共 ${cells.length} 格，全部改成「${what}」嗎？\n\n`
                 + '這個動作沒辦法復原。')) return;
    paintCells(cells);
  }

  grid.addEventListener('click', (e) => {
    const name = e.target.closest('.namec');                        // 整列
    if (name) {
      const who = name.querySelector('.nm')?.textContent.trim() || '這個人';
      bulk(`${who} 整個月`, matrix[rows.indexOf(name.closest('tr'))]);
      return;
    }
    const day = e.target.closest('.dayh');                          // 整欄
    if (day) {
      const c = [...grid.querySelectorAll('.dayh')].indexOf(day);
      bulk(`${day.dataset.day} 號全店`, matrix.map((row) => row[c]));
      return;
    }
    const wd = e.target.closest('.wdh');                            // 該星期全月
    if (wd) {
      const want = wd.dataset.weekday;
      const cols = weekdays.map((w, i) => (w === want ? i : -1)).filter((i) => i >= 0);
      bulk(`整個月的星期${wd.textContent.trim()}全店`,
           matrix.flatMap((row) => cols.map((c) => row[c])));
    }
  });

  document.getElementById('shift-clear')?.addEventListener('click', () => {
    if (!confirm('清空整個月的排班？按「儲存排班」之後才會真的生效。')) return;
    const keep = current;
    current = { shift: '', idx: -1 };
    paintCells(matrix.flat());
    current = keep;
  });

  form.addEventListener('submit', () => { dirty = false; });
  window.addEventListener('beforeunload', (e) => {
    if (dirty) { e.preventDefault(); e.returnValue = ''; }
  });
})();
