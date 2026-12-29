import asyncio
from html import escape
import logging
import os
import random
import re
import secrets
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import requests
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from google.auth.exceptions import RefreshError
from google_auth_oauthlib.flow import Flow

import apple_to_google_album as copier

# Google lets people untick the Photos box on the consent screen; we check the granted scope ourselves.
os.environ.setdefault('OAUTHLIB_RELAX_TOKEN_SCOPE', '1')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')

PREFIX = '/album-copy'
DATA_DIR = Path(os.getenv('DATA_DIR', '/var/lib/album-copy'))
PUBLIC = os.getenv('PUBLIC_BASE_URL', 'https://photos.example.com').rstrip('/')
SECRET = os.getenv('GATEWAY_SECRET', '')
MAX_BYTES = int(os.getenv('MAX_ALBUM_BYTES', str(3 * 1024**3)))
MAX_ITEMS = int(os.getenv('MAX_ALBUM_ITEMS', '1000'))
MAX_JOBS = int(os.getenv('MAX_CONCURRENT_JOBS', '2'))
MIN_FREE = int(os.getenv('MIN_FREE_BYTES', str(10 * 1024**3)))
TOKEN_KEY = os.getenv('TOKEN_KEY', '')
SYNC_INTERVAL_MIN = float(os.getenv('SYNC_INTERVAL_MIN', '60'))
MAX_SYNCS_PER_USER = int(os.getenv('MAX_SYNCS_PER_USER', '3'))
MAX_SYNCS = int(os.getenv('MAX_SYNCS', '20'))
SYNC_DAYS = (0, 1, 3, 7)
TOKEN_LIFETIME = 7 * 86400 - 2 * 3600   # Google (Testing mode) kills refresh tokens after 7 days
MAX_FAILS = 6
BUSY_RETRY = 300
CHECK_NOW_GAP = 300
KEEP_LISTED = 24 * 3600
KEEP_ROWS = 7 * 86400
sessions = {}
jobs = {}
sync_running = {}      # sync id -> user, for checks that are running right now
check_requested = {}   # sync id -> time of the last "Check now"
lock = threading.RLock()
executor = ThreadPoolExecutor(max_workers=MAX_JOBS)
log = logging.getLogger('albumcopy')
scheduler = {'stop': None, 'thread': None}

SCHEMA = '''
CREATE TABLE IF NOT EXISTS syncs (
  id TEXT PRIMARY KEY, user TEXT NOT NULL, link TEXT NOT NULL, title TEXT, album_id TEXT, album_url TEXT,
  created REAL, ends_at REAL, next_check REAL, last_check REAL, last_result TEXT,
  added_total INTEGER DEFAULT 0, status TEXT, token BLOB, fails INTEGER DEFAULT 0, finished_at REAL);
CREATE TABLE IF NOT EXISTS copied (
  sync_id TEXT, asset_id TEXT, PRIMARY KEY (sync_id, asset_id));
'''
_db_ready = set()


def db():
    path = DATA_DIR / 'sync.db'
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    os.chmod(path, 0o600)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    if str(path) not in _db_ready:
        conn.executescript(SCHEMA)
        _db_ready.add(str(path))
    return conn


def rows(query, args=()):
    conn = db()
    try:
        return conn.execute(query, args).fetchall()
    finally:
        conn.close()


def run(query, args=()):
    conn = db()
    try:
        with conn:
            return conn.execute(query, args).rowcount
    finally:
        conn.close()


def sync_available():
    try:
        Fernet(TOKEN_KEY.encode())
        return True
    except Exception:
        return False


def encrypt_token(token):
    return Fernet(TOKEN_KEY.encode()).encrypt(token.encode())


def decrypt_token(blob):
    return Fernet(TOKEN_KEY.encode()).decrypt(bytes(blob)).decode()


def make_creds(refresh_token):
    from google.oauth2.credentials import Credentials
    return Credentials(token=None, refresh_token=refresh_token, token_uri='https://oauth2.googleapis.com/token',
                       client_id=os.getenv('GOOGLE_CLIENT_ID', ''), client_secret=os.getenv('GOOGLE_CLIENT_SECRET', ''),
                       scopes=copier.SCOPES)


def refresh_creds(creds):
    from google.auth.transport.requests import Request as GoogleRequest
    creds.refresh(GoogleRequest())


def compute_ends_at(now, days, signed_in_at):
    return min(now + days * 86400, (signed_in_at or now) + TOKEN_LIFETIME)


def next_check_time(now):
    seconds = SYNC_INTERVAL_MIN * 60
    return now + max(30, seconds + random.uniform(-1, 1) * min(300, seconds / 4))


def plural(n, word):
    return f'{n} {word}{"" if n == 1 else "s"}'


def slots_used():
    return sum(not j.get('finished') for j in jobs.values()) + len(sync_running)


def user_busy(user):
    job = jobs.get(user)
    return bool(job and not job.get('finished')) or user in sync_running.values()


def revoke(creds):
    if creds:
        try:
            requests.post('https://oauth2.googleapis.com/revoke', data={'token': creds.refresh_token or creds.token}, timeout=10)
        except requests.RequestException:
            log.warning('Token revocation failed')


def release(creds, user):
    """Done with a Google sign-in. Google's revoke cancels the app's whole access for that account, so it would also
    kill the person's other active syncs: only revoke when they have none."""
    if not creds:
        return
    try:
        active = rows("SELECT COUNT(*) FROM syncs WHERE status='active' AND user=?", (user,))[0][0] if user else 0
    except Exception:
        active = 0
    if active:
        log.info('Not revoking: user=%s still has %s active sync(s)', user, active)
        return
    revoke(creds)


def cleanup():
    now = time.time()
    expired = []
    with lock:
        for sid, session in list(sessions.items()):
            if now - session['touched'] > 1800 and not session.get('job'):
                expired.append((session.get('creds'), session.get('user')))
                del sessions[sid]
        for user, job in list(jobs.items()):
            if job.get('finished') and now - job['finished'] > 3600:
                del jobs[user]
    for creds, user in expired:
        release(creds, user)


async def expire_periodically():
    while True:
        await asyncio.sleep(60)
        await asyncio.to_thread(cleanup)


@asynccontextmanager
async def lifespan(app):
    root = DATA_DIR / 'jobs'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in root.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    db().close()
    stop = threading.Event()
    thread = threading.Thread(target=scheduler_loop, args=(stop,), name='sync-scheduler', daemon=True)
    scheduler.update(stop=stop, thread=thread)
    thread.start()
    task = asyncio.create_task(expire_periodically())
    try:
        yield
    finally:
        task.cancel()
        stop.set()


app = FastAPI(lifespan=lifespan)
app.mount(PREFIX + '/static', StaticFiles(directory=Path(__file__).parent / 'static'), name='static')


@app.middleware('http')
async def gateway(request, call_next):
    if request.url.path != PREFIX + '/healthz':
        supplied = request.headers.get('x-gateway-secret', '')
        if not SECRET or not secrets.compare_digest(supplied, SECRET) or not request.headers.get('remote-user'):
            return JSONResponse({'detail': 'Forbidden'}, status_code=403)
    return await call_next(request)


def session_for(request):
    user = request.headers['remote-user']
    sid = request.cookies.get('ac_sid')
    with lock:
        session = sessions.get(sid)
        if session and session['user'] != user:
            old = sessions.pop(sid)
            release(old.get('creds'), old.get('user'))
            session = None
        if not session:
            sid = secrets.token_urlsafe(32)
            session = sessions[sid] = {'user': user, 'touched': time.time()}
        session['touched'] = time.time()
    return sid, session


def cookie(response, sid, request):
    response.set_cookie('ac_sid', sid, httponly=True, secure=request.headers.get('x-forwarded-proto', '').lower() == 'https', samesite='lax', path=PREFIX)
    return response


def flow(state=None, verifier=None):
    config = {'web': {'client_id': os.getenv('GOOGLE_CLIENT_ID', ''), 'client_secret': os.getenv('GOOGLE_CLIENT_SECRET', ''), 'auth_uri': 'https://accounts.google.com/o/oauth2/auth', 'token_uri': 'https://oauth2.googleapis.com/token'}}
    f = Flow.from_client_config(config, scopes=copier.SCOPES, state=state, code_verifier=verifier, autogenerate_code_verifier=verifier is None)
    f.redirect_uri = PUBLIC + PREFIX + '/oauth/callback'
    return f


@app.get(PREFIX + '/healthz')
def health():
    return {'ok': True}


@app.get(PREFIX + '/')
def index(request: Request):
    sid, session = session_for(request)
    host_ok = request.headers.get('x-forwarded-host', '').lower() == urlparse(PUBLIC).netloc.lower()
    if not host_ok:
        auth = f'<a class="button" href="{escape(PUBLIC + PREFIX + "/", quote=True)}">Open the secure site to sign in</a>'
    elif session.get('creds'):
        auth = '<span class="ok">✓ Google account connected</span> <button class="ghost" id="signout" type="button">Disconnect</button>'
    else:
        auth = '<a class="button" href="/album-copy/oauth/start">Sign in with Google</a>'
    flash = session.pop('flash', '')
    page = (Path(__file__).parent / 'index.html').read_text()
    page = (page.replace('{{AUTH}}', auth)
                .replace('{{SIGNED_IN}}', 'yes' if session.get('creds') else 'no')
                .replace('{{SYNC}}', 'yes' if sync_available() else 'no')
                .replace('{{FLASH}}', escape(flash))
                .replace('{{LIMIT}}', f'{MAX_BYTES / 1024**3:g} GB'))
    return cookie(HTMLResponse(page, headers={'Cache-Control': 'no-store'}), sid, request)


@app.get(PREFIX + '/oauth/start')
def oauth_start(request: Request):
    sid, session = session_for(request)
    if request.headers.get('x-forwarded-host', '').lower() != urlparse(PUBLIC).netloc.lower():
        return cookie(RedirectResponse(PUBLIC + PREFIX + '/'), sid, request)
    f = flow()
    url, state = f.authorization_url(access_type='offline', prompt='consent', include_granted_scopes='false')
    session['state'], session['verifier'] = state, f.code_verifier
    return cookie(RedirectResponse(url), sid, request)


@app.get(PREFIX + '/oauth/callback')
def oauth_callback(request: Request, state: str = '', code: str = '', error: str = ''):
    sid, session = session_for(request)
    expected = session.pop('state', '')
    verifier = session.pop('verifier', None)
    back = cookie(RedirectResponse(PREFIX + '/', status_code=303), sid, request)
    if not expected or not secrets.compare_digest(state, expected):
        session['flash'] = 'That sign-in took too long or was already used. Please sign in again.'
        return back
    if error:
        session['flash'] = ('Google sign-in was cancelled or blocked. If Google said the app is blocked or '
                            'still being tested, your Google account isn’t on the allowed list yet — ask whoever runs this server to add it.'
                            if error == 'access_denied' else 'Google sign-in failed. Please try again.')
        return back
    try:
        f = flow(state, verifier)
        f.fetch_token(code=code)
        creds = f.credentials
    except Exception as exc:
        log.warning('Google sign-in failed user=%s error_type=%s', session['user'], type(exc).__name__)
        session['flash'] = 'Google sign-in failed. Your Google account may not be on the allowed list yet — ask whoever runs this server.'
        return back
    granted = creds.granted_scopes or copier.SCOPES
    granted = set(granted.split() if isinstance(granted, str) else granted)
    if not set(copier.SCOPES) <= granted:
        release(creds, session['user'])
        session['flash'] = 'Google didn’t give permission to add photos. Sign in again and leave the Google Photos box ticked.'
        return back
    session['creds'] = creds
    session['signed_in_at'] = time.time()
    log.info('Google sign-in ok user=%s', session['user'])
    return back


def same_origin(request):
    origin = request.headers.get('origin')
    return not origin or origin.rstrip('/') == PUBLIC


@app.post(PREFIX + '/api/signout')
def signout(request: Request):
    if not same_origin(request):
        return JSONResponse({'detail': 'Forbidden'}, status_code=403)
    sid, session = session_for(request)
    release(session.pop('creds', None), session['user'])
    session.pop('signed_in_at', None)
    return cookie(JSONResponse({'ok': True}), sid, request)


def valid_link(link):
    if not isinstance(link, str):
        return False
    u = urlparse(link)
    if u.scheme != 'https' or u.username or u.password or u.port:
        return False
    return bool((u.hostname == 'photos.icloud.com' and re.fullmatch(r'/shared/album/[A-Za-z0-9_-]+/?', u.path)) or (u.hostname == 'share.icloud.com' and re.fullmatch(r'/photos/[A-Za-z0-9_-]+/?', u.path)) or (u.hostname in ('www.icloud.com', 'icloud.com') and u.path.rstrip('/') == '/sharedalbum' and re.fullmatch(r'B0[A-Za-z0-9]+', u.fragment)))


@app.post(PREFIX + '/api/jobs')
async def start_job(request: Request):
    if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json' or not same_origin(request):
        return JSONResponse({'detail': 'Forbidden'}, status_code=403)
    try:
        data = await request.json()
        link = data.get('link')
        valid = valid_link(link)
        sync_days = data.get('sync_days', 0)
    except (ValueError, TypeError, AttributeError):
        valid = False
        sync_days = 0
    if not valid:
        return JSONResponse({'detail': "That doesn't look like an iCloud shared album link."}, status_code=400)
    if type(sync_days) is not int or sync_days not in SYNC_DAYS:
        return JSONResponse({'detail': 'Choose 1, 3 or 7 days, or turn off keeping the album up to date.'}, status_code=400)
    if sync_days and not sync_available():
        return JSONResponse({'detail': "Keeping an album up to date isn't turned on for this server."}, status_code=400)
    sid, session = session_for(request)
    user = session['user']
    with lock:
        if user_busy(user):
            return cookie(JSONResponse({'detail': 'A copy is already running.'}, status_code=409), sid, request)
        if not session.get('creds'):
            return cookie(JSONResponse({'detail': 'Sign in with Google first.'}, status_code=401), sid, request)
        if sync_days:
            mine = rows("SELECT COUNT(*) FROM syncs WHERE status='active' AND user=?", (user,))[0][0]
            total = rows("SELECT COUNT(*) FROM syncs WHERE status='active'")[0][0]
            if mine >= MAX_SYNCS_PER_USER:
                return cookie(JSONResponse({'detail': f'You already have {MAX_SYNCS_PER_USER} albums being kept up to date. Stop one first, or copy this one without keeping it up to date.'}, status_code=409), sid, request)
            if total >= MAX_SYNCS:
                return cookie(JSONResponse({'detail': 'This server is already keeping as many albums up to date as it can. Copy this one without that option, or try again later.'}, status_code=429), sid, request)
        if slots_used() >= MAX_JOBS:
            return cookie(JSONResponse({'detail': 'Too many copies are running. Try again shortly.'}, status_code=429), sid, request)
        root = DATA_DIR / 'jobs'
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if shutil.disk_usage(root).free < MIN_FREE:
            return cookie(JSONResponse({'detail': 'Not enough free space. Try again later.'}, status_code=503), sid, request)
        job = {'id': secrets.token_urlsafe(24), 'phase': 'checking', 'title': None, 'total': 0, 'downloaded': 0, 'uploaded': 0, 'failed_items': [], 'album_url': None, 'error': None, 'started': time.time(), 'finished': None}
        jobs[user] = job
        creds = session.pop('creds')
        signed_in_at = session.pop('signed_in_at', None) or time.time()
        session['job'] = job['id']
        executor.submit(run_job, user, session, job, creds, link, sync_days, signed_in_at)
    return cookie(JSONResponse({'ok': True}, status_code=202), sid, request)


def begin_sync(user, job, creds, link, title, album, ids, created, sync_days, signed_in_at):
    """After a good first copy: remember the album so new photos keep being added. True if the token is now kept."""
    refresh_token = getattr(creds, 'refresh_token', None)
    if not refresh_token:
        job['sync_note'] = "Google didn't let this tool keep your sign-in, so this was a one-time copy."
        return False
    if not album.get('id'):
        job['sync_note'] = "This was a one-time copy: the new album's id wasn't available."
        return False
    try:
        with lock:
            if rows("SELECT COUNT(*) FROM syncs WHERE status='active' AND user=?", (user,))[0][0] >= MAX_SYNCS_PER_USER or \
                    rows("SELECT COUNT(*) FROM syncs WHERE status='active'")[0][0] >= MAX_SYNCS:
                job['sync_note'] = 'This was a one-time copy: too many albums are already being kept up to date.'
                return False
            now = time.time()
            sync_id = secrets.token_urlsafe(16)
            ends_at = compute_ends_at(now, sync_days, signed_in_at)
            conn = db()
            try:
                with conn:
                    conn.execute('INSERT INTO syncs (id, user, link, title, album_id, album_url, created, ends_at, next_check, last_check, last_result, added_total, status, token, fails) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,0)',
                                 (sync_id, user, link, title, album['id'], album.get('url'), now, ends_at, next_check_time(now), now,
                                  'Album copied. Watching for new photos.', 'active', encrypt_token(refresh_token)))
                    conn.executemany('INSERT OR IGNORE INTO copied (sync_id, asset_id) VALUES (?,?)',
                                     [(sync_id, ids[name]) for name in created if ids.get(name)])
            finally:
                conn.close()
        job['sync_until'] = ends_at
        log.info('Sync started user=%s sync=%s days=%s ends_at=%s', user, sync_id[:8], sync_days, int(ends_at))
        return True
    except Exception as exc:
        log.error('Could not start sync user=%s error_type=%s', user, type(exc).__name__)
        job['sync_note'] = "This was a one-time copy: keeping the album up to date couldn't be set up."
        return False


def run_job(user, session, job, creds, link, sync_days=0, signed_in_at=None):
    path = DATA_DIR / 'jobs' / job['id']
    byte_count = 0
    ids, created, album = {}, [], {}
    keep = False
    def progress(event, **data):
        with lock:
            if event == 'downloaded':
                ids[data['name']] = data.get('asset_id')
            elif event == 'item_created':
                created.append(data['name'])
            elif event == 'album_created':
                album.update(id=data.get('id'), url=data.get('url'))
            if event == 'found':
                job.update(phase='downloading', title=data['title'], total=data['total'])
            elif event == 'downloaded':
                job['downloaded'] += 1
            elif event == 'skipped':
                job['failed_items'].append(data['reason'])
            elif event == 'album_created':
                job['album_url'] = data['url']
            elif event == 'uploaded':
                job['uploaded'] = data['i']
            elif event == 'item_failed':
                job['failed_items'].append(data['message'])
            elif event == 'done':
                job['uploaded'] = data['done']
                job['album_url'] = data['url']
    log.info('Job started user=%s job=%s', user, job['id'][:8])
    try:
        path.mkdir(parents=True, mode=0o700)
        title, files = copier.download_icloud_album(link, path, progress=progress, max_bytes=MAX_BYTES, max_items=MAX_ITEMS)
        byte_count = sum(p.stat().st_size for p, _ in files)
        if not files:
            raise copier.AlbumError('Nothing to upload.')
        job['phase'] = 'uploading'
        s = requests.Session()
        s.creds = creds
        s.headers['Authorization'] = f'Bearer {creds.token}'
        copier.upload_to_google(files, title, session=s, progress=progress)
        job['phase'] = 'done'
        if sync_days:
            keep = begin_sync(user, job, creds, link, title, album, ids, created, sync_days, signed_in_at)
    except Exception as exc:
        log.error('Job failed user=%s phase=%s error_type=%s status=%s', user, job['phase'], type(exc).__name__, getattr(getattr(exc, 'response', None), 'status_code', None))
        if isinstance(exc, copier.AlbumError):
            message = str(exc)
        elif job['phase'] == 'uploading' and isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (401, 403):
            message = 'Google refused the upload — sign in again.'
        elif job['phase'] in ('checking', 'downloading') and isinstance(exc, (KeyError, TypeError, ValueError, requests.HTTPError)):
            message = "Apple's shared-album service answered in an unexpected way. Apple may have changed it — this tool needs an update. Nothing was uploaded."
        else:
            message = f"The copy could not finish. {job['uploaded']} items were uploaded."
        job.update(phase='failed', error=message)
    finally:
        shutil.rmtree(path, ignore_errors=True)
        with lock:
            session.pop('job', None)
            job['finished'] = time.time()
        if not keep:
            release(creds, user)
        log.info('Job finished user=%s phase=%s total=%s downloaded=%s uploaded=%s skipped=%s bytes=%s', user, job['phase'], job.get('total'), job.get('downloaded'), job.get('uploaded'), len(job.get('failed_items', [])), byte_count)


@app.get(PREFIX + '/api/jobs/current')
def current(request: Request):
    sid, session = session_for(request)
    with lock:
        job = jobs.get(session['user'])
        result = dict(job) if job else None
    return cookie(JSONResponse(result), sid, request)


# --------------------------------------------------------------------------
# Keeping albums up to date
# --------------------------------------------------------------------------

def finish_sync(sync_id, status, reason):
    """End a sync (ended / stopped / failed): forget the stored token and revoke it. False if it wasn't active."""
    found = rows("SELECT user, token FROM syncs WHERE id=? AND status='active'", (sync_id,))
    if not found:
        return False
    token = found[0]['token']
    if not run("UPDATE syncs SET status=?, last_result=?, token=NULL, next_check=NULL, finished_at=? WHERE id=? AND status='active'",
               (status, reason, time.time(), sync_id)):
        return False
    log.info('Sync %s user=%s sync=%s reason=%s', status, found[0]['user'], sync_id[:8], reason)
    if token:
        try:
            release(make_creds(decrypt_token(token)), found[0]['user'])
        except Exception as exc:
            log.warning('Could not revoke sync token sync=%s error_type=%s', sync_id[:8], type(exc).__name__)
    return True


def run_sync_check(sync_id):
    found = rows("SELECT * FROM syncs WHERE id=? AND status='active'", (sync_id,))
    if not found:
        with lock:
            sync_running.pop(sync_id, None)
        return
    row = found[0]
    user = row['user']
    path = DATA_DIR / 'jobs' / ('sync-' + secrets.token_hex(8))
    ids, created = {}, []
    added, error, fatal, result = 0, None, None, None
    def progress(event, **data):
        with lock:
            if event == 'downloaded':
                ids[data['name']] = data.get('asset_id')
            elif event == 'item_created':
                created.append(data['name'])
    try:
        path.mkdir(parents=True, mode=0o700)
        creds = make_creds(decrypt_token(row['token']))
        refresh_creds(creds)
        copied = {r[0] for r in rows('SELECT asset_id FROM copied WHERE sync_id=?', (sync_id,))}
        title, files = copier.download_icloud_album(row['link'], path, progress=progress, max_bytes=MAX_BYTES, max_items=MAX_ITEMS, skip_ids=copied)
        if not files:
            result = 'No new photos'
        else:
            s = requests.Session()
            s.creds = creds
            s.headers['Authorization'] = f'Bearer {creds.token}'
            copier.upload_to_google(files, title, session=s, progress=progress, album_id=row['album_id'])
            result = f'Added {plural(len(created), "new photo")}'
            if len(created) < len(files):
                result += f' ({len(files) - len(created)} couldn’t be copied and will be tried again)'
    except RefreshError:
        fatal = 'Google sign-in expired'
    except copier.AlbumGoneError as exc:
        fatal = str(exc)
    except copier.AlbumError as exc:
        error = str(exc)
    except Exception as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        if status == 401:
            fatal = 'Google sign-in expired'
        else:
            error = 'The check could not finish. It will try again.'
        log.error('Sync check failed user=%s sync=%s error_type=%s status=%s', user, sync_id[:8], type(exc).__name__, status)
    finally:
        new_ids = [ids[n] for n in created if ids.get(n)]
        try:
            conn = db()
            try:
                with conn:
                    conn.executemany('INSERT OR IGNORE INTO copied (sync_id, asset_id) VALUES (?,?)', [(sync_id, i) for i in new_ids])
            finally:
                conn.close()
        except Exception as exc:
            log.error('Could not save copied ids sync=%s error_type=%s', sync_id[:8], type(exc).__name__)
        added = len(new_ids)
        shutil.rmtree(path, ignore_errors=True)
        now = time.time()
        try:
            if fatal:
                finish_sync(sync_id, 'failed', fatal)
            elif error:
                fails = (row['fails'] or 0) + 1
                if fails >= MAX_FAILS:
                    finish_sync(sync_id, 'failed', f'Stopped after {MAX_FAILS} failed checks. Last problem: {error}')
                else:
                    run("UPDATE syncs SET fails=?, last_check=?, last_result=?, added_total=added_total+?, next_check=? WHERE id=? AND status='active'",
                        (fails, now, error, added, next_check_time(now), sync_id))
            else:
                run("UPDATE syncs SET fails=0, last_check=?, last_result=?, added_total=added_total+?, next_check=? WHERE id=? AND status='active'",
                    (now, result, added, next_check_time(now), sync_id))
        finally:
            with lock:
                sync_running.pop(sync_id, None)
        log.info('Sync check user=%s sync=%s added=%s outcome=%s', user, sync_id[:8], added, 'failed' if fatal else 'error' if error else 'ok')


def scheduler_tick(now=None):
    now = now or time.time()
    for old in rows("SELECT id FROM syncs WHERE status!='active' AND finished_at < ?", (now - KEEP_ROWS,)):
        run('DELETE FROM syncs WHERE id=?', (old['id'],))
    run('DELETE FROM copied WHERE sync_id NOT IN (SELECT id FROM syncs)')
    for row in rows("SELECT id, user, ends_at FROM syncs WHERE status='active' AND next_check <= ? ORDER BY next_check", (now,)):
        sync_id = row['id']
        if now >= row['ends_at']:
            finish_sync(sync_id, 'ended', 'Finished. The time you picked is up.')
            continue
        root = DATA_DIR / 'jobs'
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with lock:
            if sync_id in sync_running:
                continue
            if user_busy(row['user']) or slots_used() >= MAX_JOBS or shutil.disk_usage(root).free < MIN_FREE:
                run("UPDATE syncs SET next_check=? WHERE id=? AND status='active'", (now + BUSY_RETRY, sync_id))
                continue
            sync_running[sync_id] = row['user']
        executor.submit(run_sync_check, sync_id)


def scheduler_loop(stop):
    while not stop.wait(60):
        try:
            scheduler_tick()
        except Exception as exc:
            log.error('Sync scheduler error error_type=%s', type(exc).__name__)


def sync_view(row):
    return {'id': row['id'], 'title': row['title'], 'album_url': row['album_url'], 'status': row['status'], 'ends_at': row['ends_at'],
            'last_check': row['last_check'], 'last_result': row['last_result'], 'added_total': row['added_total'] or 0,
            'finished_at': row['finished_at'], 'checking': row['id'] in sync_running}


def sync_post_ok(request):
    return request.headers.get('content-type', '').split(';')[0].strip().lower() == 'application/json' and same_origin(request)


@app.get(PREFIX + '/api/syncs')
def list_syncs(request: Request):
    user = request.headers['remote-user']
    found = rows("SELECT * FROM syncs WHERE user=? AND (status='active' OR finished_at > ?) ORDER BY created DESC", (user, time.time() - KEEP_LISTED))
    return JSONResponse([sync_view(r) for r in found], headers={'Cache-Control': 'no-store'})


def own_sync(request, sync_id):
    found = rows('SELECT * FROM syncs WHERE id=? AND user=?', (sync_id, request.headers['remote-user']))
    return found[0] if found else None


@app.post(PREFIX + '/api/syncs/{sync_id}/stop')
def stop_sync(sync_id: str, request: Request):
    if not sync_post_ok(request):
        return JSONResponse({'detail': 'Forbidden'}, status_code=403)
    row = own_sync(request, sync_id)
    if not row:
        return JSONResponse({'detail': 'Not found.'}, status_code=404)
    finish_sync(sync_id, 'stopped', 'Stopped.')
    return {'ok': True}


@app.post(PREFIX + '/api/syncs/{sync_id}/check')
def check_sync(sync_id: str, request: Request):
    if not sync_post_ok(request):
        return JSONResponse({'detail': 'Forbidden'}, status_code=403)
    row = own_sync(request, sync_id)
    if not row:
        return JSONResponse({'detail': 'Not found.'}, status_code=404)
    if row['status'] != 'active':
        return JSONResponse({'detail': 'This one has finished.'}, status_code=409)
    now = time.time()
    with lock:
        if sync_id in sync_running:
            return JSONResponse({'detail': 'Already checking.'}, status_code=409)
        if now - max(row['last_check'] or 0, check_requested.get(sync_id, 0)) < CHECK_NOW_GAP:
            return JSONResponse({'detail': 'It was checked a moment ago. Try again in a few minutes.'}, status_code=429)
        check_requested[sync_id] = now
    run("UPDATE syncs SET next_check=? WHERE id=? AND status='active'", (now, sync_id))
    return {'ok': True}
