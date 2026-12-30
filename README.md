# CT Transfer — macOS client for `ct.point.py`

A desktop client for the existing `ct.point.py` server. **The server does not change**:
the app uses the same protocol and the same AES key, and file bytes are only sent
AES-CTR encrypted, just like with `ct.client.py`.

## Run

```bash
cd ct-app
./run.sh                 # first run creates .venv and installs PySide6 + cryptography
```

or build a real app bundle:

```bash
./build_macos_app.sh     # → dist/CT Transfer.app
```

1. **Connect** (⌘K): server URL (`http://host:8080`) and the same Base64 key you pass to `--key`.
   **Test** checks that the server is reachable and accepts the key. The key is saved in the macOS Keychain.
2. **Browse** (⌘O): lists every file the server shares, with size and part count. Multi-select, then **Download**.
   **Add by Path…** (⇧⌘O) takes an absolute server path instead.
3. Each download shows a segmented progress bar, **one segment per 64 MB part**:
   blue = downloading (lighter = in progress right now), green = done and verified,
   orange = paused, red = failed. Below the bar you see speed, ETA and which parts are active.

Per-row buttons: ▶/⏸ start/pause · ↻ restart from scratch · 📂 show in Finder · ✕ remove.
The toolbar has the same actions, plus Resume All / Pause All.

## What's better than `ct.client.py`

| | ct.client.py | CT Transfer |
|---|---|---|
| Pause / resume | Ctrl-C, then each part is re-hashed and **re-downloaded whole** | resumes **at the byte** where it stopped (`/download` accepts any range) |
| Integrity | hash only checked *before* downloading | every part is checked against the server's SHA-256 **after** download and re-fetched if it doesn't match |
| Memory | holds each 64 MB part in RAM | streams and decrypts on the fly (256 KB buffers) |
| Network errors | part silently skipped, file left broken | up to 5 retries with back-off; the row turns red with the reason if it still fails |
| Existing local file | always reused | asks: Resume (verify and keep matching parts) / Replace / Keep Both |
| State | none | survives app restarts; unfinished downloads resume automatically (optional) |

## Settings (⌘,)

* Download folder
* Parallel parts per file (default 4)
* Files downloaded at the same time (default 2; the rest wait in a queue)
* Verify every part (default on)
* Resume unfinished downloads on launch

App state is kept in `~/Library/Application Support/CT Transfer/` (`settings.json`, `transfers.json`).
Keys are stored only in the Keychain (service “CT Transfer”).

## Security notes

The app doesn't weaken anything: file content on the wire is always AES-CTR ciphertext with a fresh random IV
per request, and `/initiate` and `/check` requests are encrypted. Some things are fixed by the `ct.point.py`
protocol and can't be improved from the client side alone:

* `/download` requests and the `/initiate` response carry the **file path and size in plaintext**,
  and `/check` returns the part's SHA-256 in plaintext.
* There is no MAC on the stream. Tampering can't reveal content, but it can corrupt it. With
  “Verify every part” on, the app detects this and re-downloads the part.
* Plain HTTP: use a VPN/SSH tunnel or an HTTPS reverse proxy if the path or size is sensitive
  (the app accepts `https://` URLs).

## Files

* `ct_engine.py` — protocol and transfer engine, no GUI dependencies (usable from scripts)
* `ct_config.py` — settings and Keychain storage
* `ct_app.py` — PySide6 GUI
