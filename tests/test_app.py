import base64
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from google.auth.exceptions import RefreshError
import requests

import apple_to_google_album as cli
from app import main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(main, 'SECRET', 'secret')
    monkeypatch.setattr(main, 'MIN_FREE', 0)
    monkeypatch.setattr(main, 'revoke', lambda c: None)
    main.sessions.clear()
    main.jobs.clear()
    with TestClient(main.app, headers={'x-gateway-secret': 'secret', 'remote-user': 'alice', 'x-forwarded-host': 'photos.example.com'}) as c:
        yield c


def test_gateway_and_binding(client):
    assert client.get('/album-copy/', headers={'x-gateway-secret': 'wrong'}).status_code == 403
    client.get('/album-copy/')
    sid = client.cookies['ac_sid']
    main.sessions[sid]['creds'] = object()
    client.get('/album-copy/', headers={'remote-user': 'bob'})
    assert sid not in main.sessions
    assert not main.sessions[client.cookies['ac_sid']].get('creds')


@pytest.mark.parametrize('link,valid', [('https://photos.icloud.com/shared/album/abc', True), ('https://photos.icloud.com/shared/album/Example_Album-Code123', True), ('https://share.icloud.com/photos/0a-B_c', True), ('https://photos.icloud.com/shared/album/ab%2Fc', False), ('https://share.icloud.com/photos/abc', True), ('https://www.icloud.com/sharedalbum/#B0abc', True), ('https://evil.com/shared/album/abc', False), ('https://photos.icloud.com.evil.com/shared/album/abc', False)])
def test_links(link, valid):
    assert main.valid_link(link) == valid


def test_job_conflict_and_validation(client):
    assert client.post('/album-copy/api/jobs', json={'link': 'bad'}).status_code == 400
    main.jobs['alice'] = {'finished': None}
    assert client.post('/album-copy/api/jobs', json={'link': 'https://share.icloud.com/photos/abc'}).status_code == 409


def test_cloudkit_size_cap(tmp_path, monkeypatch):
    responses = iter([{'results': [{'zoneID': {}, 'anonymousPublicAccess': {'databasePartition': 'https://host', 'token': 'x'}}]}, {'records': [{'recordName': 'm', 'recordType': 'CPLMaster', 'fields': {'resOriginalRes': {'value': {'size': 100, 'downloadURL': 'https://x'}}}}, {'recordType': 'CPLAsset', 'fields': {'masterRef': {'value': {'recordName': 'm'}}}}]}])
    monkeypatch.setattr(cli.requests, 'post', lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: next(responses)))
    with pytest.raises(cli.AlbumError, match='limit'):
        cli.download_cloudkit_album('key', tmp_path, max_bytes=10)


@pytest.mark.parametrize('fail', [False, True])
def test_job_cleanup_and_progress(tmp_path, monkeypatch, fail):
    monkeypatch.setattr(main, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(main, 'revoke', lambda c: None)
    def download(link, path, progress, **kwargs):
        progress('found', title='Trip', total=1)
        (path / 'a.jpg').write_bytes(b'123')
        progress('downloaded', n=1, total=1, name='a.jpg')
        if fail:
            raise cli.AlbumError('failed')
        return 'Trip', [(path / 'a.jpg', '')]
    def upload(files, title, session, progress):
        progress('uploaded', i=1, total=1, name='a.jpg')
        progress('done', done=1, total=1, url='https://example.com')
    monkeypatch.setattr(cli, 'download_icloud_album', download)
    monkeypatch.setattr(cli, 'upload_to_google', upload)
    job = {'id': 'test', 'phase': 'checking', 'downloaded': 0, 'uploaded': 0, 'failed_items': [], 'finished': None}
    main.run_job('alice', {'job': 'test'}, job, SimpleNamespace(token='secret'), 'link')
    assert not (tmp_path / 'jobs' / 'test').exists()
    assert job['downloaded'] == 1
    assert job['uploaded'] == (0 if fail else 1)
    assert job['phase'] == ('failed' if fail else 'done')


def test_cli_main_prints(tmp_path, monkeypatch, capsys):
    (tmp_path / 'a.jpg').write_bytes(b'x')
    monkeypatch.setattr('sys.argv', ['cli', '--folder', str(tmp_path)])
    monkeypatch.setattr(cli, 'upload_to_google', lambda *a: print('Uploaded'))
    cli.main()
    assert 'Found 1 media files' in capsys.readouterr().out


def test_oauth_errors_come_back_as_page_messages(client):
    r = client.get('/album-copy/oauth/callback?state=x&code=y', follow_redirects=False)
    assert r.status_code == 303 and r.headers['location'] == '/album-copy/'
    assert 'sign in again' in client.get('/album-copy/').text
    sid = client.cookies['ac_sid']
    main.sessions[sid]['state'] = 'st'
    client.get('/album-copy/oauth/callback?state=st&error=access_denied', follow_redirects=False)
    page = client.get('/album-copy/').text
    assert 'allowed list' in page and 'data-signed-in="no"' in page
    assert 'allowed list' not in client.get('/album-copy/').text  # shown once


def test_other_host_gets_link_not_signin(client):
    page = client.get('/album-copy/', headers={'x-forwarded-host': '192.0.2.10'}).text
    assert 'https://photos.example.com/album-copy/' in page and '/album-copy/oauth/start' not in page
    r = client.get('/album-copy/oauth/start', headers={'x-forwarded-host': '192.0.2.10'}, follow_redirects=False)
    assert r.headers['location'] == 'https://photos.example.com/album-copy/'


# --------------------------------------------------------------------------
# Keeping albums up to date
# --------------------------------------------------------------------------

class FakeDownload:
    def __init__(self, chunks=(b'xx',)):
        self.chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, n):
        return iter(self.chunks)


def b64(text):
    return {'value': base64.b64encode(text.encode()).decode()}


def ck_record_pages():
    def master(name, fname):
        return {'recordName': name, 'recordType': 'CPLMaster', 'fields': {'filenameEnc': b64(fname), 'resOriginalRes': {'value': {'size': 100, 'downloadURL': 'https://dl/${f}'}}}}
    def asset(rid, master_name):
        return {'recordName': rid, 'recordType': 'CPLAsset', 'fields': {'masterRef': {'value': {'recordName': master_name}}}}
    return [{'results': [{'zoneID': {}, 'anonymousPublicAccess': {'databasePartition': 'https://host', 'token': 'x'}}]},
            {'records': [master('m1', 'one.jpg'), master('m2', 'two.jpg'), asset('a1', 'm1'), asset('a2', 'm2')]}]


def test_cloudkit_skip_ids_and_asset_ids(tmp_path, monkeypatch):
    responses = iter(ck_record_pages())
    monkeypatch.setattr(cli.requests, 'post', lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: next(responses)))
    fetched = []
    monkeypatch.setattr(cli.requests, 'get', lambda url, **k: fetched.append(url) or FakeDownload())
    events = []
    # 200 bytes in the album, but only 100 will be downloaded: the byte cap only counts those.
    title, files = cli.download_cloudkit_album('key', tmp_path, progress=lambda e, **d: events.append((e, d)), max_bytes=150, max_items=2, skip_ids={'a1'})
    assert [p.name for p, _ in files] == ['0002_two.jpg'] and fetched == ['https://dl/two.jpg']
    assert ('already_copied', {'n': 1, 'total': 2, 'asset_id': 'a1'}) in events
    assert [d for e, d in events if e == 'downloaded'] == [{'n': 2, 'total': 2, 'name': '0002_two.jpg', 'asset_id': 'a2'}]
    assert not (tmp_path / '0001_one.jpg').exists()


def test_cloudkit_item_cap_stays_on_whole_album(tmp_path, monkeypatch):
    responses = iter(ck_record_pages())
    monkeypatch.setattr(cli.requests, 'post', lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: next(responses)))
    with pytest.raises(cli.AlbumError, match='2 items'):
        cli.download_cloudkit_album('key', tmp_path, max_items=1, skip_ids={'a1'})


def test_legacy_skip_ids_and_asset_ids(tmp_path, monkeypatch):
    def photo(guid, ck):
        return {'photoGuid': guid, 'derivatives': {'big': {'checksum': ck, 'fileSize': '100'}}}
    asked = []
    def post(host, token, endpoint, payload):
        if endpoint == 'webstream':
            return host, {'streamName': 'Old', 'photos': [photo('g1', 'c1'), photo('g2', 'c2')]}
        asked.append(payload['photoGuids'])
        return host, {'items': {'c2': {'url_location': 'dl.example', 'url_path': '/two.jpg'}}}
    monkeypatch.setattr(cli, 'icloud_post', post)
    monkeypatch.setattr(cli.requests, 'get', lambda url, **k: FakeDownload())
    events = []
    title, files = cli.download_icloud_album('https://www.icloud.com/sharedalbum/#B0abc', tmp_path, progress=lambda e, **d: events.append((e, d)), max_bytes=150, skip_ids={'g1'})
    assert asked == [['g2']]
    assert [p.name for p, _ in files] == ['0001_two.jpg']
    assert ('already_copied', {'asset_id': 'g1'}) in events
    assert [d['asset_id'] for e, d in events if e == 'downloaded'] == ['g2']


class FakeResp:
    def __init__(self, payload=None, text=''):
        self.payload, self.text, self.ok = payload or {}, text, True

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class FakeGoogle:
    def __init__(self, results=None):
        self.posts, self.results = [], results
        self.creds = SimpleNamespace(expired=False)
        self.headers = {}

    def post(self, url, json=None, data=None, headers=None, timeout=None):
        self.posts.append((url.rsplit('/', 1)[-1], json))
        if url.endswith('/uploads'):
            return FakeResp(text='token')
        if url.endswith('/albums'):
            return FakeResp({'id': 'new-album', 'productUrl': 'https://photos.example/new'})
        n = len(json['newMediaItems'])
        return FakeResp({'newMediaItemResults': self.results or [{'status': {'message': 'Success'}}] * n})


def photo_files(tmp_path, *names):
    files = []
    for name in names:
        (tmp_path / name).write_bytes(b'x')
        files.append((tmp_path / name, ''))
    return files


def test_upload_creates_album_and_returns_id(tmp_path):
    s, events = FakeGoogle(), []
    result = cli.upload_to_google(photo_files(tmp_path, 'a.jpg'), 'Trip', session=s, progress=lambda e, **d: events.append((e, d)))
    assert result == (1, 1, 'https://photos.example/new', 'new-album')
    assert ('album_created', {'title': 'Trip', 'url': 'https://photos.example/new', 'id': 'new-album'}) in events


def test_upload_into_existing_album(tmp_path):
    s = FakeGoogle()
    result = cli.upload_to_google(photo_files(tmp_path, 'a.jpg'), 'Trip', session=s, album_id='existing')
    assert result == (1, 1, None, 'existing')
    assert [name for name, _ in s.posts] == ['uploads', 'mediaItems:batchCreate']   # no album created
    assert s.posts[-1][1]['albumId'] == 'existing'


def test_upload_nothing_into_existing_album_does_nothing():
    s = FakeGoogle()
    assert cli.upload_to_google([], 'Trip', session=s, album_id='existing') == (0, 0, None, 'existing')
    assert s.posts == []


def test_item_created_only_for_successful_results(tmp_path):
    ok, bad = {'status': {'message': 'Success'}}, {'status': {'code': 3, 'message': 'Bad'}}
    s, events = FakeGoogle([ok, bad, ok]), []
    done, total, _, _ = cli.upload_to_google(photo_files(tmp_path, 'a.jpg', 'b.jpg', 'c.jpg'), 'T', session=s, progress=lambda e, **d: events.append((e, d)), album_id='x')
    assert (done, total) == (2, 3)
    assert [d['name'] for e, d in events if e == 'item_created'] == ['a.jpg', 'c.jpg']
    assert [d for e, d in events if e == 'item_failed'] == [{'message': 'Bad'}]


@pytest.fixture
def sync_env(client, tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'TOKEN_KEY', Fernet.generate_key().decode())
    revoked = []
    monkeypatch.setattr(main, 'revoke', lambda c: revoked.append(getattr(c, 'refresh_token', None)))
    monkeypatch.setattr(main, 'make_creds', lambda rt: SimpleNamespace(token='access', refresh_token=rt, expired=False))
    monkeypatch.setattr(main, 'refresh_creds', lambda c: None)
    main.sync_running.clear()
    main.check_requested.clear()
    return SimpleNamespace(client=client, revoked=revoked, path=tmp_path)


def add_sync(sid='s1', user='alice', status='active', ends_at=None, next_check=0, fails=0, copied=(), finished_at=None, last_check=0, token='refresh-secret'):
    now = time.time()
    main.run('INSERT INTO syncs (id, user, link, title, album_id, album_url, created, ends_at, next_check, last_check, last_result, added_total, status, token, fails, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)',
             (sid, user, 'https://share.icloud.com/photos/abc', 'Trip', 'alb', 'https://photos.example/alb', now, ends_at or now + 86400, next_check, last_check, 'ok', status,
              main.encrypt_token(token) if token else None, fails, finished_at))
    for aid in copied:
        main.run('INSERT INTO copied VALUES (?,?)', (sid, aid))


def sync_row(sid='s1'):
    return main.rows('SELECT * FROM syncs WHERE id=?', (sid,))[0]


def copied_ids(sid='s1'):
    return {r[0] for r in main.rows('SELECT asset_id FROM copied WHERE sync_id=?', (sid,))}


def fake_album(monkeypatch, items, calls):
    def download(link, path, progress, max_bytes=None, max_items=None, skip_ids=None):
        calls['skip'] = set(skip_ids or ())
        calls['dir'] = path
        progress('found', title='Trip', total=len(items))
        files = []
        for n, (aid, name) in enumerate(items, 1):
            if aid in calls['skip']:
                progress('already_copied', asset_id=aid)
                continue
            (path / name).write_bytes(b'x')
            progress('downloaded', n=n, total=len(items), name=name, asset_id=aid)
            files.append((path / name, ''))
        return 'Trip', files
    def upload(files, title, session=None, progress=None, album_id=None):
        calls['album_id'] = album_id
        if album_id is None:
            progress('album_created', title=title, url='https://photos.example/alb', id='alb')
        for p, _ in files:
            if p.name not in calls.get('fail', ()):
                progress('item_created', name=p.name)
        progress('done', done=len(files), total=len(files), url=None)
        return len(files), len(files), None, album_id or 'alb'
    monkeypatch.setattr(cli, 'download_icloud_album', download)
    monkeypatch.setattr(cli, 'upload_to_google', upload)


def new_job():
    return {'id': 'j1', 'phase': 'checking', 'downloaded': 0, 'uploaded': 0, 'failed_items': [], 'finished': None}


def test_sync_days_validation(sync_env):
    c = sync_env.client
    link = 'https://share.icloud.com/photos/abc'
    for bad in (2, 30, -1, '3', True, None, 1.5):
        assert c.post('/album-copy/api/jobs', json={'link': link, 'sync_days': bad}).status_code == 400
    main.TOKEN_KEY = ''
    assert c.post('/album-copy/api/jobs', json={'link': link, 'sync_days': 3}).status_code == 400   # not set up on this server


def test_start_with_sync_passes_days_on(sync_env, monkeypatch):
    c, submitted = sync_env.client, []
    monkeypatch.setattr(main, 'executor', SimpleNamespace(submit=lambda *a: submitted.append(a)))
    c.get('/album-copy/')
    main.sessions[c.cookies['ac_sid']].update(creds=object(), signed_in_at=1234.0)
    assert c.post('/album-copy/api/jobs', json={'link': 'https://share.icloud.com/photos/abc', 'sync_days': 3}).status_code == 202
    assert submitted[0][-2:] == (3, 1234.0)


def test_sync_limits(sync_env, monkeypatch):
    c = sync_env.client
    link = 'https://share.icloud.com/photos/abc'
    c.get('/album-copy/')
    sid = c.cookies['ac_sid']
    main.sessions[sid]['creds'] = object()
    for i in range(3):
        add_sync(f'a{i}')
    r = c.post('/album-copy/api/jobs', json={'link': link, 'sync_days': 1})
    assert r.status_code == 409 and '3 albums' in r.json()['detail']
    for i in range(3):
        main.run('UPDATE syncs SET user=? WHERE id=?', ('someone', f'a{i}'))
    monkeypatch.setattr(main, 'MAX_SYNCS', 3)
    r = c.post('/album-copy/api/jobs', json={'link': link, 'sync_days': 1})
    assert r.status_code == 429
    monkeypatch.setattr(main.executor, 'submit', lambda *a: None)
    assert c.post('/album-copy/api/jobs', json={'link': link}).status_code == 202   # a plain copy is not limited


def test_ends_at_is_capped_by_the_google_token(monkeypatch):
    now = time.time()
    assert main.compute_ends_at(now, 1, now) == pytest.approx(now + 86400)
    assert main.compute_ends_at(now, 7, now - 3 * 86400) == pytest.approx(now - 3 * 86400 + 7 * 86400 - 7200)
    assert main.compute_ends_at(now, 7, now) == pytest.approx(now + 7 * 86400 - 7200)


def test_first_copy_with_sync_keeps_token_encrypted(sync_env, monkeypatch):
    calls = {'fail': {'0002_b.jpg'}}
    fake_album(monkeypatch, [('x1', '0001_a.jpg'), ('x2', '0002_b.jpg')], calls)
    job, now = new_job(), time.time()
    creds = SimpleNamespace(token='access', refresh_token='refresh-secret')
    main.run_job('alice', {'job': 'j1'}, job, creds, 'https://share.icloud.com/photos/abc', 7, now - 3 * 86400)
    assert job['phase'] == 'done' and sync_env.revoked == []
    row = sync_row(job_sync_id())
    assert row['status'] == 'active' and row['album_id'] == 'alb' and row['title'] == 'Trip' and row['user'] == 'alice'
    assert row['ends_at'] == pytest.approx(now - 3 * 86400 + 7 * 86400 - 7200, abs=5) and job['sync_until'] == row['ends_at']
    assert copied_ids(row['id']) == {'x1'}   # x2 wasn't created, so it will be tried again
    assert b'refresh-secret' not in bytes(row['token']) and main.decrypt_token(row['token']) == 'refresh-secret'
    assert b'refresh-secret' not in (sync_env.path / 'sync.db').read_bytes()
    assert oct((sync_env.path / 'sync.db').stat().st_mode & 0o777) == '0o600'


def job_sync_id():
    return main.rows('SELECT id FROM syncs')[0][0]


def test_failed_first_copy_makes_no_sync(sync_env, monkeypatch):
    def download(*a, **k):
        raise cli.AlbumError('nope')
    monkeypatch.setattr(cli, 'download_icloud_album', download)
    job = new_job()
    main.run_job('alice', {}, job, SimpleNamespace(token='t', refresh_token='refresh-secret'), 'link', 3, time.time())
    assert job['phase'] == 'failed' and main.rows('SELECT * FROM syncs') == [] and sync_env.revoked == ['refresh-secret']


def test_no_refresh_token_means_one_time_copy(sync_env, monkeypatch):
    fake_album(monkeypatch, [('x1', '0001_a.jpg')], {})
    job = new_job()
    main.run_job('alice', {}, job, SimpleNamespace(token='t', refresh_token=None), 'link', 3, time.time())
    assert job['phase'] == 'done' and 'one-time' in job['sync_note'] and main.rows('SELECT * FROM syncs') == []


def test_sync_check_adds_only_new_items(sync_env, monkeypatch):
    add_sync(copied=['x1'])
    main.sync_running['s1'] = 'alice'
    calls = {}
    fake_album(monkeypatch, [('x1', '0001_a.jpg'), ('x2', '0002_b.jpg')], calls)
    main.run_sync_check('s1')
    row = sync_row()
    assert calls['skip'] == {'x1'} and calls['album_id'] == 'alb'
    assert copied_ids() == {'x1', 'x2'} and row['added_total'] == 1 and row['last_result'] == 'Added 1 new photo'
    assert row['status'] == 'active' and row['fails'] == 0 and row['next_check'] > time.time() + 3000
    assert not calls['dir'].exists() and main.sync_running == {}
    # nothing new the next time
    main.sync_running['s1'] = 'alice'
    calls['fail'] = ()
    main.run_sync_check('s1')
    assert sync_row()['last_result'] == 'No new photos' and sync_row()['added_total'] == 1


def test_sync_check_error_then_failure_after_six(sync_env, monkeypatch):
    def boom(*a, **k):
        raise requests.ConnectionError('secret-url')
    monkeypatch.setattr(cli, 'download_icloud_album', boom)
    add_sync(fails=4)
    main.sync_running['s1'] = 'alice'
    main.run_sync_check('s1')
    row = sync_row()
    assert row['status'] == 'active' and row['fails'] == 5 and 'try again' in row['last_result'] and 'secret' not in row['last_result']
    main.sync_running['s1'] = 'alice'
    main.run_sync_check('s1')
    row = sync_row()
    assert row['status'] == 'failed' and row['token'] is None and sync_env.revoked == ['refresh-secret']


def test_album_gone_fails_the_sync(sync_env, monkeypatch):
    def gone(*a, **k):
        raise cli.AlbumGoneError("This album isn't open to the public.")
    monkeypatch.setattr(cli, 'download_icloud_album', gone)
    add_sync()
    main.sync_running['s1'] = 'alice'
    main.run_sync_check('s1')
    row = sync_row()
    assert row['status'] == 'failed' and "isn't open to the public" in row['last_result'] and row['token'] is None


def test_invalid_grant_fails_and_wipes_token(sync_env, monkeypatch):
    def expired(creds):
        raise RefreshError('invalid_grant: Token has been expired or revoked.')
    monkeypatch.setattr(main, 'refresh_creds', expired)
    add_sync()
    main.sync_running['s1'] = 'alice'
    main.run_sync_check('s1')
    row = sync_row()
    assert row['status'] == 'failed' and row['last_result'] == 'Google sign-in expired' and row['token'] is None
    assert sync_env.revoked == ['refresh-secret']


def test_upload_401_fails_the_sync(sync_env, monkeypatch):
    fake_album(monkeypatch, [('x1', '0001_a.jpg')], {})
    def upload(*a, **k):
        raise requests.HTTPError(response=SimpleNamespace(status_code=401))
    monkeypatch.setattr(cli, 'upload_to_google', upload)
    add_sync()
    main.sync_running['s1'] = 'alice'
    main.run_sync_check('s1')
    assert sync_row()['status'] == 'failed' and sync_row()['token'] is None


def test_expiry_ends_sync_and_revokes(sync_env):
    now = time.time()
    add_sync(ends_at=now - 10, next_check=now - 5)
    main.scheduler_tick()
    row = sync_row()
    assert row['status'] == 'ended' and row['token'] is None and sync_env.revoked == ['refresh-secret']


def test_stop_only_by_owner(sync_env):
    c = sync_env.client
    add_sync()
    assert c.post('/album-copy/api/syncs/s1/stop', json={}, headers={'remote-user': 'bob'}).status_code == 404
    assert sync_row()['status'] == 'active' and sync_env.revoked == []
    assert c.post('/album-copy/api/syncs/s1/stop').status_code == 403   # JSON required
    assert c.post('/album-copy/api/syncs/s1/stop', json={}, headers={'origin': 'https://evil.example'}).status_code == 403
    assert c.post('/album-copy/api/syncs/s1/stop', json={}).status_code == 200
    row = sync_row()
    assert row['status'] == 'stopped' and row['token'] is None and sync_env.revoked == ['refresh-secret']


def test_check_now_once_per_five_minutes(sync_env):
    c = sync_env.client
    add_sync(next_check=time.time() + 3000, last_check=time.time() - 3600)
    assert c.post('/album-copy/api/syncs/s1/check', json={}, headers={'remote-user': 'bob'}).status_code == 404
    assert c.post('/album-copy/api/syncs/s1/check', json={}).status_code == 200
    assert sync_row()['next_check'] <= time.time()
    assert c.post('/album-copy/api/syncs/s1/check', json={}).status_code == 429


def test_list_syncs_hides_tokens_and_old_finished(sync_env):
    c, now = sync_env.client, time.time()
    add_sync('s1')
    add_sync('s2', status='stopped', finished_at=now - 3600, token=None)
    add_sync('s3', status='stopped', finished_at=now - 2 * 86400, token=None)
    add_sync('s4', user='bob')
    main.sync_running['s1'] = 'alice'
    data = c.get('/album-copy/api/syncs').json()
    assert {s['id'] for s in data} == {'s1', 's2'}
    assert all('token' not in s and 'link' not in s for s in data)
    assert next(s for s in data if s['id'] == 's1')['checking'] is True


def test_scheduler_skips_busy_user_and_runs_others(sync_env, monkeypatch):
    submitted = []
    monkeypatch.setattr(main, 'executor', SimpleNamespace(submit=lambda fn, sid: submitted.append(sid)))
    add_sync('s1', user='alice')
    add_sync('s2', user='bob')
    main.jobs['alice'] = {'finished': None}   # alice has a manual copy running
    before = time.time()
    main.scheduler_tick()
    assert submitted == ['s2'] and main.sync_running == {'s2': 'bob'}
    assert sync_row('s1')['next_check'] >= before + 290   # retried in ~5 minutes
    submitted.clear()
    main.scheduler_tick(now=time.time() + 400)   # alice still busy, bob's is already running
    assert submitted == []


def test_scheduler_respects_global_job_slots(sync_env, monkeypatch):
    submitted = []
    monkeypatch.setattr(main, 'executor', SimpleNamespace(submit=lambda fn, sid: submitted.append(sid)))
    monkeypatch.setattr(main, 'MAX_JOBS', 1)
    main.jobs['carol'] = {'finished': None}
    add_sync('s1')
    main.scheduler_tick()
    assert submitted == [] and sync_row()['status'] == 'active'
    main.jobs['carol']['finished'] = time.time()
    main.scheduler_tick(now=time.time() + 400)
    assert submitted == ['s1']


def test_old_finished_rows_are_deleted_after_a_week(sync_env):
    add_sync('old', status='stopped', finished_at=time.time() - 8 * 86400, token=None, copied=['x'])
    add_sync('new', status='stopped', finished_at=time.time() - 86400, token=None)
    main.scheduler_tick()
    assert [r['id'] for r in main.rows('SELECT id FROM syncs')] == ['new'] and copied_ids('old') == set()


def test_revoke_skipped_while_user_has_other_active_syncs(sync_env):
    # Google's revoke cancels the app's whole access for the account, so it must not run while another sync lives.
    add_sync('a', token='rt-a')
    add_sync('b', token='rt-b')
    assert main.finish_sync('a', 'stopped', 'Stopped.')
    assert sync_row('a')['token'] is None and sync_env.revoked == []      # 'b' still active: no revoke
    main.release(SimpleNamespace(refresh_token='one-off', token='x'), 'alice')
    assert sync_env.revoked == []                                         # one-time copy finishing: no revoke either
    assert main.finish_sync('b', 'stopped', 'Stopped.')
    assert sync_env.revoked == ['rt-b']                                   # last one: revoked
    main.release(SimpleNamespace(refresh_token='other', token='y'), 'bob')
    assert sync_env.revoked == ['rt-b', 'other']
