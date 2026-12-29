# iCloud album → Google Photos

Copy an iCloud **shared album** into a new Google Photos album: every photo and video, with captions, straight from the album's public link. No Apple sign-in needed.

There are two ways to use it:

- **Command line**: one Python script, run on your own computer. Start here.
- **Web app**: a small page you host for family and friends. It can also keep an album up to date for a few days.

> This is a personal project. It reads shared albums through Apple endpoints that aren't documented, so it can stop working if Apple changes them. It isn't affiliated with Apple or Google.

## Before you start

1. **Make the iCloud album public.** In Photos on iPhone, open the shared album, tap the people icon, turn on **Public Website**, then **Share Link**. Anyone with that link can see the album, so turn it off again when you're done.
2. **Get a Google sign-in for the tool.** In the [Google Cloud console](https://console.cloud.google.com/), make a project, enable the **Photos Library API**, and create an OAuth client ID (**Desktop app** for the command line, **Web application** for the web app). While the project is in Testing mode, add each Google account that will use it as a **test user**.

The tool only asks for `photoslibrary.appendonly`: it can add photos, but can't see or delete the ones you have.

## Command line

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install requests google-auth-oauthlib
```

Save the Desktop app client file next to the script as `client_secret.json`, then:

```sh
# from a shared album link
python apple_to_google_album.py --link "https://www.icloud.com/sharedalbum/#B0XXXXXXXXXXXXX"

# or from a folder of photos you already have
python apple_to_google_album.py --folder ~/Desktop/TripPhotos --title "Trip"
```

A browser opens for the Google sign-in the first time. When it finishes, open the new album in Google Photos and tap **Share**: Google no longer lets apps share albums for you.

`client_secret.json` and `token.json` are private. Git ignores both; don't share them.

### Links that work

| Link | Quality |
|---|---|
| `photos.icloud.com/shared/album/…` and `share.icloud.com/photos/…` | Full-size originals, or the edited version if the owner edited it |
| `www.icloud.com/sharedalbum/#B0…` | The largest version Apple offers for that album |

## Web app

A FastAPI app with one page: sign in with Google, paste the link, watch the progress. Photos are downloaded to a private temporary folder, uploaded, then deleted.

**It has no login of its own.** It must sit behind a reverse proxy that signs people in. For every request the proxy must:

- send `x-gateway-secret` with the value of `GATEWAY_SECRET` (anything without it gets a 403)
- send `remote-user` with the signed-in person's name, replacing any value the browser sent
- send `x-forwarded-host` and `x-forwarded-proto`
- pass the path through unchanged: everything is under `/album-copy/`

Don't expose the app's own port (8140) to the internet.

### Settings

| Variable | Needed | What it is |
|---|---|---|
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | yes | The Web application OAuth client |
| `GATEWAY_SECRET` | yes | A long random value shared with your proxy |
| `PUBLIC_BASE_URL` | yes | Your address, such as `https://photos.example.com` |
| `DATA_DIR` | no | Working folder (default `/var/lib/album-copy`) |
| `TOKEN_KEY` | no | Turns on "Keep adding new photos" (below) |
| `MAX_ALBUM_BYTES`, `MAX_ALBUM_ITEMS` | no | Limits per album (3 GB, 1000 items) |
| `MAX_CONCURRENT_JOBS`, `MIN_FREE_BYTES` | no | Copies at once (2), and free disk space to keep (10 GB) |
| `SYNC_INTERVAL_MIN`, `MAX_SYNCS_PER_USER`, `MAX_SYNCS` | no | Minutes between checks (60), and how many albums can be kept up to date (3 each, 20 in all) |

Add `PUBLIC_BASE_URL/album-copy/oauth/callback` as a redirect URI on the Google client.

### Keep adding new photos

With `TOKEN_KEY` set, people can have an album checked about once an hour for 1, 3 or 7 days, and new photos are added to the same Google album. Deleting a photo in iCloud doesn't delete it from Google Photos. Seven days is the most, because Google ends sign-ins after that while a project is in Testing mode.

During that time the Google sign-in is stored encrypted in `DATA_DIR/sync.db`, and it's erased when the time is up or you press Stop. Without this option, sign-ins are only held in memory. Make a key with:

```sh
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Install on a Linux server

`deploy/` has a systemd unit and an install script. First create an `albumcopy` system user, a private `/var/lib/album-copy` folder it owns, and `/etc/album-copy.env` (readable by root only) with the settings above. Then run `sudo sh deploy/install.sh` from the project folder. Run one worker only: progress is kept in memory.

## Development

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

The tests use fake Apple and Google responses, so they need no accounts.

## License

[MIT](LICENSE)
