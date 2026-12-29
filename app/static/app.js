(() => {
  const $ = id => document.getElementById(id);
  const signedIn = document.body.dataset.signedIn === 'yes';
  const PHASE = {
    checking: 'Looking up the album on iCloud…',
    downloading: 'Downloading the originals from iCloud…',
    uploading: 'Uploading to Google Photos…',
    done: 'Finished.',
    failed: 'The copy stopped.',
  };
  let timer = null;
  let dismissed = false;

  function setBar(bar, text, n, total) {
    $(bar).style.width = total ? Math.min(100, (100 * n) / total) + '%' : '0';
    $(text).textContent = total ? `${n} of ${total}` : '';
  }

  function showForm(enabled) {
    $('step-link').classList.toggle('dim', !enabled);
    $('link').disabled = !enabled;
    $('start').disabled = !enabled;
    $('sync-days').disabled = !enabled;
  }

  function render(job) {
    const running = job && !job.finished;
    showForm(signedIn && !running);
    if (!job || (dismissed && !running)) { $('step-progress').hidden = true; return; }
    $('step-progress').hidden = false;
    $('job-title').textContent = job.title ? `“${job.title}”` : 'Your album';
    $('job-status').textContent = PHASE[job.phase] || '';
    setBar('dl-bar', 'dl-text', job.downloaded, job.total);
    setBar('up-bar', 'up-text', job.uploaded, job.total);
    $('job-error').textContent = job.error || '';
    const skipped = (job.failed_items || []).length;
    $('job-skipped').textContent = skipped ? `${skipped} item${skipped === 1 ? '' : 's'} couldn't be copied.` : '';
    const doneBox = $('job-done');
    doneBox.hidden = !job.finished;
    $('album-link').hidden = !job.album_url;
    if (job.album_url) $('album-link').href = job.album_url;
    if (job.finished && !job.album_url) $('job-done').querySelector('p').hidden = true;
    if (job.finished && !signedIn) $('again').textContent = 'Sign in again to copy another album';
    $('sync-note').textContent = job.sync_note || '';
    $('watching').hidden = !(job.finished && job.sync_until);
    if (job.sync_until) $('watching').textContent = `Watching for new photos until ${when(job.sync_until)}.`;
  }

  function when(ts) {
    return new Date(ts * 1000).toLocaleString([], { weekday: 'long', hour: 'numeric', minute: '2-digit' });
  }

  function ago(ts) {
    if (!ts) return 'not yet';
    const m = Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
    if (m < 1) return 'just now';
    if (m < 60) return `${m} min ago`;
    const h = Math.round(m / 60);
    return h < 24 ? `${h} hour${h === 1 ? '' : 's'} ago` : `${Math.round(h / 24)} days ago`;
  }

  function button(label, cls, onclick, disabled) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.className = cls;
    b.disabled = !!disabled;
    b.addEventListener('click', onclick);
    return b;
  }

  async function syncAction(id, action, note) {
    note.textContent = '';
    try {
      const r = await fetch(`/album-copy/api/syncs/${encodeURIComponent(id)}/${action}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        note.textContent = j.detail || 'Something went wrong. Please try again.';
        return;
      }
    } catch (_) {
      note.textContent = 'Couldn’t reach the server. Please try again.';
      return;
    }
    loadSyncs();
  }

  function renderSyncs(list) {
    const ul = $('sync-list');
    $('step-syncs').hidden = !list.length;
    ul.replaceChildren();
    for (const s of list) {
      const li = document.createElement('li');
      const head = document.createElement('div');
      head.className = 'sync-head';
      const name = document.createElement(s.album_url && s.album_url.startsWith('https://') ? 'a' : 'span');
      name.textContent = s.title || 'Album';
      if (name.tagName === 'A') { name.href = s.album_url; name.target = '_blank'; name.rel = 'noopener'; }
      const state = document.createElement('span');
      state.className = 'sync-state';
      state.textContent = s.status === 'active' ? `until ${when(s.ends_at)}`
        : { ended: 'ended', stopped: 'stopped', failed: 'stopped (problem)' }[s.status] || s.status;
      head.append(name, state);
      const meta = document.createElement('p');
      meta.className = 'hint';
      const n = s.added_total;
      meta.textContent = s.status === 'active'
        ? (s.checking ? 'Checking now… · ' : `Last checked ${ago(s.last_check)} · `) + `Added ${n} new photo${n === 1 ? '' : 's'} so far`
        : `${s.last_result || ''} · Added ${n} new photo${n === 1 ? '' : 's'}`;
      const note = document.createElement('p');
      note.className = 'error';
      li.append(head, meta);
      if (s.status === 'active') {
        if (s.last_result && !s.checking) {
          const r = document.createElement('p');
          r.className = 'hint';
          r.textContent = s.last_result;
          li.append(r);
        }
        const row = document.createElement('div');
        row.className = 'sync-buttons';
        row.append(button('Check now', 'ghost', () => syncAction(s.id, 'check', note), s.checking),
                   button('Stop', 'ghost', () => syncAction(s.id, 'stop', note)));
        li.append(row);
      }
      li.append(note);
      ul.append(li);
    }
  }

  async function loadSyncs() {
    try {
      const r = await fetch('/album-copy/api/syncs', { cache: 'no-store' });
      if (r.ok) renderSyncs(await r.json());
    } catch (_) { /* try again at the next poll */ }
  }

  async function poll() {
    try {
      const r = await fetch('/album-copy/api/jobs/current', { cache: 'no-store' });
      if (r.status === 401 || r.status === 403) { location.reload(); return; }
      const job = await r.json();
      render(job);
      if (job && job.finished) loadSyncs();
      clearTimeout(timer);
      if (job && !job.finished) timer = setTimeout(poll, 1500);
    } catch (_) {
      $('job-status').textContent = 'Lost touch with the server — retrying…';
      clearTimeout(timer);
      timer = setTimeout(poll, 4000);
    }
  }

  $('form').addEventListener('submit', async e => {
    e.preventDefault();
    $('form-error').textContent = '';
    $('start').disabled = true;
    try {
      const r = await fetch('/album-copy/api/jobs', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ link: $('link').value.trim(), sync_days: Number($('sync-days').value) || 0 }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) {
        $('form-error').textContent = j.detail || 'Something went wrong. Please try again.';
        $('start').disabled = false;
        if (r.status === 401) setTimeout(() => location.reload(), 1500);
        return;
      }
      dismissed = false;
      $('link').value = '';
      poll();
    } catch (_) {
      $('form-error').textContent = 'Couldn’t reach the server. Please try again.';
      $('start').disabled = false;
    }
  });

  $('again').addEventListener('click', () => {
    if (!signedIn) { location.href = '/album-copy/oauth/start'; return; }
    dismissed = true;
    $('step-progress').hidden = true;
    $('link').focus();
  });

  const out = $('signout');
  if (out) out.addEventListener('click', async () => {
    await fetch('/album-copy/api/signout', { method: 'POST' });
    location.reload();
  });

  $('sync-opt').hidden = document.body.dataset.sync !== 'yes';
  showForm(signedIn);
  poll();
  loadSyncs();
  setInterval(loadSyncs, 30000);
})();
