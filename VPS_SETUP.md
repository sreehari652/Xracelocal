# XRace VPS Backend — 3D Track Converter Setup Guide

Documentation for configuring the **XRace Django VPS backend** (`/opt/xrace_backend`) to automatically convert uploaded **`.fbx`** 3D track files into **`.glb`** files for **Three.js** and **Unity (`XRace3D.exe` + `glTFast`)**.

> **Security Note:** Never commit SSH passwords, API keys, or `.env` secrets to this file or Git.

---

## 1. Server Overview

- **Project Path:** `/opt/xrace_backend`
- **Virtualenv:** `/opt/xrace_backend/myenv`
- **OS:** Ubuntu Linux (`plucky`, x86_64)
- **Active Services:**
  - `gunicorn_race.service` — Django HTTP API (`https://xraceapi.zyberspace.in`)
  - `daphne_race.service` — ASGI / WebSocket daemon
  - `celery-worker-xrace.service` & `celery-beat-xrace.service` — Background tasks
  - `nginx.service` — Reverse proxy & `/media/` file serving

---

## 2. Required System Packages

### Primary Converter: `assimp-utils` (Recommended)
Used to convert `.fbx` → `.glb` (glTF 2.0 binary). Preferred over `FBX2glTF` because Assimp-exported `.fbx` files keep their **exact real-world scale (`1 unit = 1 m`), colors, textures, and clean geometry** without vertex spikes.

```bash
sudo apt-get update
sudo apt-get install -y assimp-utils
assimp version
```

Test manual conversion:
```bash
assimp export input.fbx output.glb -f glb2
```

### Legacy Fallback: `FBX2glTF` (Optional)
Previously installed at `/usr/local/bin/FBX2glTF`. Keep only as a fallback if needed.

> **Python / `pip` packages needed:** None. Conversion uses Python's built-in `subprocess`, `tempfile`, and `django.core.files.File`.

---

## 3. How Auto-Conversion Works in Django

- **Model:** `Track` in `/opt/xrace_backend/myadmin/models.py`
  - `track_layout_csv` (`upload_to="track_layouts/"`) — Accepts `.csv`, `.fbx`, or `.glb` uploads.
  - `track_glb` (`upload_to="track_layouts_glb/"`) — Automatically populated with the converted `.glb` when a `.fbx` or `.glb` is uploaded.
  - `convert_track_layout_to_glb()` — Uses `assimp export <fbx_path> <glb_path> -f glb2` (with clean error logging), saves into `track_glb`, and clears `track_glb` if a non-3D `.csv` is uploaded or cleared.
- **API:** `/api/tournament-structure/?slug=...` in `/opt/xrace_backend/api/views.py`
  - Returns **`track_glb_url`** (absolute URL to `track_glb`) and **`track_layout_url`** (absolute URL to `track_layout_csv`).
  - Returns empty `track_csv` (`""`) for binary `.fbx`/`.glb` files (does not attempt UTF-8 decoding).

---

## 4. Useful Maintenance Commands

### Re-convert all existing `.fbx` tracks in the database
```bash
cd /opt/xrace_backend
source myenv/bin/activate
python manage.py convert_existing_tracks --force
```

### Restart Django after code changes
```bash
sudo systemctl restart gunicorn_race.service
sudo systemctl status gunicorn_race.service --no-pager
```

### Check recent Gunicorn logs
```bash
sudo journalctl -u gunicorn_race.service -n 50 --no-pager
```

### Check media directories
```bash
ls -lh /opt/xrace_backend/media/track_layouts/
ls -lh /opt/xrace_backend/media/track_layouts_glb/
```
