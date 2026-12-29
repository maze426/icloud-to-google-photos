#!/usr/bin/env python3
"""
apple_to_google_album.py
Copy an Apple (iCloud) Shared Album into a new Google Photos album.

Source options:
  1. A public iCloud shared-album link (album needs "Public Website" turned on):
       python apple_to_google_album.py --link "https://www.icloud.com/sharedalbum/#B0XXXXXXXXXXXXX"
  2. A local folder of photos you already exported from the album:
       python apple_to_google_album.py --folder ~/Desktop/TripPhotos --title "Trip 2026"

Setup (one time):
  pip install requests google-auth-oauthlib
  Put your Google OAuth "Desktop app" client file next to this script as client_secret.json
  (Google Cloud Console -> enable "Photos Library API" -> OAuth client ID -> Desktop app).

Note: Google removed API sharing in 2025, so after the upload finishes,
open the album in Google Photos and tap Share yourself.
"""

import argparse
import json
import mimetypes
import os
import re
import sys
import time
from pathlib import Path

import requests

mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/heif", ".heif")

SCOPES = ["https://www.googleapis.com/auth/photoslibrary.appendonly"]
GPHOTOS = "https://photoslibrary.googleapis.com/v1"
BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
MEDIA_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp",
             ".mov", ".mp4", ".m4v", ".avi", ".tif", ".tiff"}


# --------------------------------------------------------------------------
# iCloud shared album download
# --------------------------------------------------------------------------

class AlbumError(Exception):
    pass


class AlbumGoneError(AlbumError):
    """The album can't be found or is no longer public (permanent, not a hiccup)."""


def emit(progress, event, **data):
    if progress:
        progress(event, **data)
    elif event == "found":
        print(f"Found '{data['title']}' with {data['total']} items.")
    elif event in ("downloaded", "uploaded"):
        n = data.get("n", data.get("i"))
        print(f"  [{n}/{data['total']}] {event} {data['name']}")
    elif event == "skipped":
        print(f"  [{data['n']}/{data['total']}] {data['reason']}, skipping")
    elif event == "album_created":
        print(f"Created Google Photos album '{data['title']}'.")
    elif event == "item_failed":
        print(f"  ! an item failed: {data['message']}")
    elif event == "done":
        print(f"\nDone: {data['done']}/{data['total']} items.")
        print(f"Open it here and tap Share: {data['url']}")


def check_limits(size, count, max_bytes, max_items):
    if max_items is not None and count > max_items:
        raise AlbumError(f"This album has {count} items; the limit is {max_items}.")
    if max_bytes is not None and size > max_bytes:
        def human(n):
            return f"{n / 1024**3:.1f} GB" if n >= 1024**3 else f"{n / 1024**2:.0f} MB"
        raise AlbumError(f"This album is {human(size)}; the limit is {human(max_bytes)}.")


def token_from_link(link: str) -> str:
    m = re.search(r"#([A-Za-z0-9]+)", link)
    if not m:
        raise AlbumError("Couldn't find the album token in that link (the part after '#').")
    return m.group(1)


def icloud_host(token: str) -> str:
    if token[0] == "A":
        partition = BASE62.index(token[1])
    else:
        partition = BASE62.index(token[1]) * 62 + BASE62.index(token[2])
    return f"p{partition:02d}-sharedstreams.icloud.com"


def icloud_post(host: str, token: str, endpoint: str, payload: dict):
    """POST to the shared-stream API, following Apple's 330 host redirect."""
    for _ in range(3):
        url = f"https://{host}/{token}/sharedstreams/{endpoint}"
        r = requests.post(url, data=json.dumps(payload),
                          headers={"Content-Type": "text/plain",
                                   "Origin": "https://www.icloud.com"},
                          timeout=60)
        if r.status_code == 330:
            host = r.json()["X-Apple-MMe-Host"]
            continue
        if r.status_code == 404:
            raise AlbumGoneError("Album not found. Make sure 'Public Website' is turned on for the shared album.")
        r.raise_for_status()
        return host, r.json()
    raise AlbumError("iCloud kept redirecting; try again later.")


def best_derivative(photo: dict):
    """Pick the largest available version (skip video poster frames)."""
    ders = photo.get("derivatives", {})
    candidates = [(k, v) for k, v in ders.items() if k != "PosterFrame"]
    if not candidates:
        return None
    _, d = max(candidates, key=lambda kv: int(kv[1].get("fileSize", 0)))
    return d["checksum"]


CK = "https://ckdatabasews.icloud.com/database/1/com.apple.photos.cloud/production"
CK_HEADERS = {"Origin": "https://photos.icloud.com", "Content-Type": "text/plain"}


def _b64text(field: dict) -> str:
    import base64
    try:
        return base64.b64decode(field["value"]).decode("utf-8", "replace").strip()
    except Exception:
        return ""


def download_cloudkit_album(key: str, out_dir: Path, progress=None, max_bytes=None, max_items=None, skip_ids=None):
    """New-style links (photos.icloud.com/shared/album/<key>), served via CloudKit.
    These give the full-resolution originals. Items whose id (the CPLAsset recordName)
    is in skip_ids are not downloaded."""
    skip_ids = skip_ids or set()
    r = requests.post(f"{CK}/public/records/resolve", params={"sharing_url_key": key},
                      headers=CK_HEADERS, data=json.dumps({"shortGUIDs": [{"value": key}]}),
                      timeout=60)
    r.raise_for_status()
    res = r.json()["results"][0]
    if "serverErrorCode" in res or "zoneID" not in res:
        raise AlbumGoneError("Couldn't find that album. Check the link.")
    if "anonymousPublicAccess" not in res:
        raise AlbumGoneError("This album isn't open to the public. Turn on 'Public Website' for it and try again.")
    pub = res["anonymousPublicAccess"]
    host = pub["databasePartition"].replace(":443", "")
    title = res.get("share", {}).get("fields", {}).get("cloudkit.title", {}).get("value") or "Shared album"

    records, marker = [], None
    while True:
        body = {"query": {"recordType": "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted"},
                "zoneID": res["zoneID"], "resultsLimit": 200}
        if marker:
            body["continuationMarker"] = marker
        q = requests.post(f"{host}/database/1/com.apple.photos.cloud/production/shared/records/query",
                          params={"remapEnums": "true", "sharing_url_key": key,
                                  "publicAccessAuthToken": pub["token"]},
                          headers=CK_HEADERS, data=json.dumps(body), timeout=60)
        q.raise_for_status()
        d = q.json()
        records += d.get("records", [])
        marker = d.get("continuationMarker")
        if not marker:
            break

    masters = {x["recordName"]: x["fields"] for x in records if x["recordType"] == "CPLMaster"}
    assets = [(x.get("recordName"), x["fields"]) for x in records if x["recordType"] == "CPLAsset"]
    emit(progress, "found", title=title, total=len(assets))
    size = 0
    for rid, a in assets:
        if rid in skip_ids:
            continue
        m = masters.get(a.get("masterRef", {}).get("value", {}).get("recordName"))
        if m:
            edited = next ( (k for k in ("resVidFullRes", "resJPEGFullRes") if k in a), None)
            resource = a[edited] if edited else m.get("resOriginalRes")
            if resource and max_bytes is not None:
                size += int(resource["value"]["size"])
    check_limits(size, len(assets), max_bytes, max_items)
    streamed = 0

    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for n, (rid, a) in enumerate(assets, 1):
        if rid in skip_ids:
            emit(progress, "already_copied", n=n, total=len(assets), asset_id=rid)
            continue
        m = masters.get(a.get("masterRef", {}).get("value", {}).get("recordName"))
        if not m:
            emit(progress, "skipped", n=n, total=len(assets), reason="missing original")
            continue
        name = _b64text(m["filenameEnc"]) if "filenameEnc" in m else f"item_{n}"
        # Use the edited version if the owner edited it, otherwise the original.
        edited = next((k for k in ("resVidFullRes", "resJPEGFullRes") if k in a), None)
        res_field = a[edited] if edited else m.get("resOriginalRes")
        if not res_field:
            emit(progress, "skipped", n=n, total=len(assets), reason=f"no downloadable file for {name}")
            continue
        if edited:
            name = Path(name).stem + ("_edited.mov" if edited == "resVidFullRes" else "_edited.jpg")
        url = res_field["value"]["downloadURL"].replace("${f}", name)
        dest = out_dir / f"{n:04d}_{name}"
        if not dest.exists():
            with requests.get(url, stream=True, timeout=300) as dl:
                dl.raise_for_status()
                tmp = dest.with_suffix(dest.suffix + ".part")
                with open(tmp, "wb") as f:
                    for chunk in dl.iter_content(1 << 20):
                        streamed += len(chunk)
                        if max_bytes is not None and streamed > max_bytes * 1.05:
                            check_limits(streamed, 0, max_bytes, None)
                        f.write(chunk)
                tmp.rename(dest)
        emit(progress, "downloaded", n=n, total=len(assets), name=dest.name, asset_id=rid)
        caption = _b64text(a["captionEnc"]) if "captionEnc" in a else ""
        files.append((dest, caption))
    return title, files


def download_icloud_album(link: str, out_dir: Path, progress=None, max_bytes=None, max_items=None, skip_ids=None):
    skip_ids = skip_ids or set()
    m = re.search(r"/shared/album/([A-Za-z0-9_-]+)", link) or \
        re.search(r"share\.icloud\.com/photos/([A-Za-z0-9_-]+)", link)
    if m:
        return download_cloudkit_album(m.group(1), out_dir, progress=progress, max_bytes=max_bytes,
                                       max_items=max_items, skip_ids=skip_ids)
    token = token_from_link(link)
    host = icloud_host(token)
    host, stream = icloud_post(host, token, "webstream", {"streamCtag": None})

    title = stream.get("streamName") or "Shared album"
    photos = stream.get("photos", [])
    emit(progress, "found", title=title, total=len(photos))
    size = 0
    for p in photos:
        ck = best_derivative(p)
        if ck and p.get("photoGuid") not in skip_ids:
            size += int(next(d for d in p["derivatives"].values() if d.get("checksum") == ck).get("fileSize", 0))
    check_limits(size, len(photos), max_bytes, max_items)
    streamed = 0

    # Map checksum -> photo info
    wanted = {}
    for p in photos:
        ck = best_derivative(p)
        if ck:
            if p.get("photoGuid") in skip_ids:
                emit(progress, "already_copied", asset_id=p["photoGuid"])
                continue
            wanted[ck] = p

    # Ask for download URLs in batches
    urls = {}
    guids = [p["photoGuid"] for p in wanted.values()]
    for i in range(0, len(guids), 25):
        host, res = icloud_post(host, token, "webasseturls",
                                {"photoGuids": guids[i:i + 25]})
        for ck, item in res.get("items", {}).items():
            urls[ck] = f"https://{item['url_location']}{item['url_path']}"

    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for n, (ck, p) in enumerate(wanted.items(), 1):
        url = urls.get(ck)
        if not url:
            emit(progress, "skipped", n=n, total=len(wanted), reason="no URL for one item")
            continue
        name = Path(url.split("?")[0]).name or f"{p['photoGuid']}.jpg"
        # Prefix with order number so names never collide
        dest = out_dir / f"{n:04d}_{name}"
        if not dest.exists():
            with requests.get(url, stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        streamed += len(chunk)
                        if max_bytes is not None and streamed > max_bytes * 1.05:
                            check_limits(streamed, 0, max_bytes, None)
                        f.write(chunk)
        emit(progress, "downloaded", n=n, total=len(wanted), name=dest.name, asset_id=p.get("photoGuid"))
        files.append((dest, p.get("caption") or ""))
    return title, files


# --------------------------------------------------------------------------
# Google Photos upload
# --------------------------------------------------------------------------

def google_session(script_dir: Path) -> requests.Session:
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from google.auth.transport.requests import Request

    token_file = script_dir / "token.json"
    secret_file = script_dir / "client_secret.json"
    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not secret_file.exists():
                raise AlbumError(f"Missing {secret_file}. See setup notes at the top of this script.")
            flow = InstalledAppFlow.from_client_secrets_file(str(secret_file), SCOPES)
            creds = flow.run_local_server(port=0)
        token_file.write_text(creds.to_json())

    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {creds.token}"
    s.creds = creds
    s.token_file = token_file
    return s


def refresh_if_needed(s: requests.Session):
    """Access tokens last ~1 hour; refresh so long uploads don't fail midway."""
    from google.auth.transport.requests import Request
    if s.creds.expired:  # True a few minutes before actual expiry
        s.creds.refresh(Request())
        if getattr(s, "token_file", None):
            s.token_file.write_text(s.creds.to_json())
        s.headers["Authorization"] = f"Bearer {s.creds.token}"


def upload_bytes(s: requests.Session, path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    for attempt in range(4):
        refresh_if_needed(s)
        with open(path, "rb") as f:
            r = s.post(f"{GPHOTOS}/uploads", data=f, headers={
                "Content-Type": "application/octet-stream",
                "X-Goog-Upload-Content-Type": mime,
                "X-Goog-Upload-Protocol": "raw",
            }, timeout=600)
        if r.ok:
            return r.text
        time.sleep(2 ** attempt)
    r.raise_for_status()


def upload_to_google(files, title: str, script_dir: Path = None, session=None, progress=None, album_id=None):
    """Upload files into a new Google Photos album, or into the existing album `album_id`.
    Returns (done, total, album_url, album_id)."""
    if album_id and not files:
        return 0, 0, None, album_id
    s = session if session is not None else google_session(script_dir)
    if album_id:
        album = {"id": album_id}
    else:
        r = s.post(f"{GPHOTOS}/albums", json={"album": {"title": title}})
        r.raise_for_status()
        album = r.json()
        emit(progress, "album_created", title=title, url=album.get("productUrl"), id=album.get("id"))

    pending = []
    pending_names = []
    done = 0

    def flush():
        nonlocal done
        if not pending:
            return
        refresh_if_needed(s)
        r = s.post(f"{GPHOTOS}/mediaItems:batchCreate",
                   json={"albumId": album["id"], "newMediaItems": pending})
        r.raise_for_status()
        # Results come back in the same order as the batch.
        for i, res in enumerate(r.json().get("newMediaItemResults", [])):
            status = res.get("status", {})
            if status.get("code", 0) not in (0, None) and status.get("message") != "Success":
                emit(progress, "item_failed", message=status.get("message"))
            else:
                done += 1
                if i < len(pending_names):
                    emit(progress, "item_created", name=pending_names[i])
        pending.clear()
        pending_names.clear()

    for i, (path, caption) in enumerate(files, 1):
        tok = upload_bytes(s, path)
        item = {"simpleMediaItem": {"uploadToken": tok, "fileName": path.name}}
        if caption:
            item["description"] = caption[:1000]
        pending.append(item)
        pending_names.append(path.name)
        emit(progress, "uploaded", i=i, total=len(files), name=path.name)
        if len(pending) == 50:   # API limit per batch
            flush()
    flush()

    emit(progress, "done", done=done, total=len(files), url=album.get("productUrl"))
    return done, len(files), album.get("productUrl"), album["id"]


# --------------------------------------------------------------------------

def _main():
    ap = argparse.ArgumentParser(description="Copy an Apple shared album to Google Photos.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--link", help="Public iCloud shared album link")
    src.add_argument("--folder", help="Folder of photos exported from the album")
    ap.add_argument("--title", help="Name for the Google Photos album")
    ap.add_argument("--download-dir", default="icloud_download",
                    help="Where to save files when using --link (default: ./icloud_download)")
    args = ap.parse_args()

    script_dir = Path(__file__).resolve().parent

    if args.link:
        title, files = download_icloud_album(args.link, Path(args.download_dir).expanduser())
    else:
        folder = Path(args.folder).expanduser()
        files = [(p, "") for p in sorted(folder.iterdir())
                 if p.suffix.lower() in MEDIA_EXT]
        title = folder.name
        print(f"Found {len(files)} media files in {folder}.")

    if not files:
        raise AlbumError("Nothing to upload.")
    upload_to_google(files, args.title or title, script_dir)


def main():
    try:
        _main()
    except AlbumError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
