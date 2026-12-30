# XRace 3D — Project Overview & Progress Guide

A simple, plain-English guide to how the **XRace Live 3D RC Racing System** works, what is already built, and what comes next. Written so both non-3D beginners and new developers can understand the whole project in a few minutes.

---

## 1. What This Project Is

**XRace** tracks real physical RC cars on a race track using **UWB (Ultra-Wideband) sensors** and **IMU sensors**, and displays the race live in **3D** on two screens at the same time:

1. **Web Control Desk (Chrome + Three.js)** — For race marshals to pick tournaments, assign tags, start/finish/restart races, and see a live 3D track view.
2. **Standalone 3D Broadcast App (`XRace3D.exe` built in Unity 6)** — For a big screen, TV, or projector showing the live 3D race with smooth camera controls and dynamic track switching.

---

## 2. How the Whole System Connects

```mermaid
flowchart LR
    A["UWB Anchors & Car IMUs\n(Wi-Fi UDP / future Ethernet)"] -->|"UDP :4210 (ranges)\nUDP :4211 (IMU)"| B["ws_bridge.py\n(Race Brain & Telemetry Server)"]
    VPS["VPS Django API\n(xraceapi.zyberspace.in)\nConverts .fbx -> .glb"] -->|"track_glb_url"| C["Chrome Control Desk\n(Django + Three.js)\ntag_manager.html"]
    C <-->|"WebSocket :8001\n(load_track / admin_start /\nstate_update / anchors)"| B
    B -->|"WebSocket :8001\n(track_changed + state_update)"| D["XRace3D.exe\n(Unity 6 + glTFast)"]
```

**Key Rule (Industry Standard):**
- **`ws_bridge.py`** is the **single source of truth**. It calculates car positions, filters noise, counts laps, tracks collisions, and broadcasts everything over WebSocket (`ws://192.168.29.13:8001/`).
- Neither Chrome nor Unity talks directly to the UWB anchors. If a display crashes or restarts, the race timing in `ws_bridge.py` keeps running safely.

---

## 3. Project Files & Ports

### Local Project (`d:\Zybo Projects\Ongoing Projects\Xracelocal`)
| File | What It Does |
| :--- | :--- |
| **`ws_bridge.py`** | **The Race Brain.** Listens on UDP **`4210`** (UWB ranges) and UDP **`4211`** (IMU), runs 3-layer filtering (L1 spike / L2 median / L3 Kalman), computes laps/checkpoints/collisions, broadcasts live JSON over WebSocket **`8001`** (`0.0.0.0:8001`). |
| **`race/templates/race/tag_manager.html`** | **Web Control Desk + Three.js 3D Viewer.** Selects tournaments/groups from `xraceapi.zyberspace.in`, assigns tags, controls race state, renders the live 3D track & cars, and sends `load_track` to `ws_bridge.py`. |
| **`race/views.py` & `race/urls.py`** | Serves the web UI plus `/local-track-fbx/` (local fallback) and `/track-fbx-proxy/` (CORS proxy for remote track files). |
| **`RaceTrack_V7_mockup.fbx`** | Designer's 3D track file (`14.64 m × 4.88 m` footprint, `~0.47 m` overpass bridge height). |

### Unity Project (`D:\Zybo Projects\Ongoing Projects\XRace3D`)
| File | What It Does |
| :--- | :--- |
| **`Assets/Scripts/RaceClient.cs`** | Connects to `ws://192.168.29.13:8001/` (`NativeWebSocket`), spawns & smoothly moves 3D RC cars, and dynamically downloads, caches, and loads `.glb` tracks via **`glTFast`**. |
| **`Assets/Scripts/CameraController.cs`** | Smooth Unity 6 camera controller (New Input System): Left-drag = orbit, Right/Middle-drag = pan, Scroll = zoom, Keys `1`/`R` = ISO, `2` = Top-Down, `3` = Side View. |
| **`Assets/Tracks/RaceTrack_V7_named.fbx`** | Fixed local copy of `RaceTrack_V7_mockup.fbx` with 226 unique material names (`Mat_001`..`Mat_226`) used as fallback track in the Editor. |

### Network & Ports
- **Current Bridge LAN IP:** `192.168.29.13` (configured in `ws_bridge.py`, `tag_manager.html`, and `RaceManager -> RaceClient` in Unity).
- **UWB Ranges Input:** UDP `4210`
- **Car IMU Input:** UDP `4211`
- **WebSocket Broadcast:** TCP `8001` (`ws://192.168.29.13:8001/`)
- **Local Django Web UI:** `http://127.0.0.1:8000/` (or `http://192.168.29.13:8000/` across Wi-Fi)

---

## 4. How Track Loading Works (No Rebuilding `.exe`!)

1. The 3D designer exports a track (`.fbx` or `.glb`) and it is uploaded to the **VPS Django Admin** (`Track.track_layout_csv`).
2. The VPS automatically converts `.fbx` → **`.glb`** (using `FBX2glTF`) and stores it in `track_glb`.
3. The API (`https://xraceapi.zyberspace.in/api/tournament-structure/?slug=...`) returns:
   - **`track_glb_url`** (e.g., `https://xraceapi.zyberspace.in/media/track_layouts_glb/RaceTrack_V7_named.glb`)
   - **`track_layout_url`** (original `.fbx` URL)
4. When you select a tournament in Chrome:
   - **Three.js** loads `track_glb_url` with `GLTFLoader`.
   - Chrome sends `{ type: "load_track", track_glb_url, track_name }` to `ws_bridge.py`.
   - `ws_bridge.py` broadcasts **`{ type: "track_changed", track_glb_url, track_name }`** to all connected screens.
   - **Unity (`XRace3D.exe`)** downloads the `.glb` once, caches it locally in `Application.persistentDataPath/track_cache/`, and displays it immediately — **no manual imports or `.exe` rebuilds needed for future tournaments!**

---

## 5. How Anchor Positions Work (Single Source of Truth)

UWB hardware sends **4 distances** (ranges from `A0, A1, A2, A3`), not `(x, y)` coordinates. `ws_bridge.py` uses **`ANCHOR_POSITIONS_M`** to turn those distances into car positions.

- **Only edit `ANCHOR_POSITIONS_M` inside `ws_bridge.py`** (values are in **metres** and auto-converted to cm internally):
  ```python
  ANCHOR_POSITIONS_M = {
      0: (-7.32, -2.44),
      1: ( 7.32, -2.44),
      2: ( 7.32,  2.44),
      3: (-7.32,  2.44),
  }
  ```
- **Why minus signs?** The 3D track has `(0, 0)` at its **center** (`14.64 m` long = `7.32 m` left + `7.32 m` right; `4.88 m` wide = `2.44 m` down + `2.44 m` up).
- **`tag_manager.html`** automatically reads `msg.anchors` from `ws_bridge.py` on WebSocket connect and draws the dashed cyan anchor box. **Unity** does not need any changes when anchors move or increase.
- **`MAX_RANGE_M`** is set to `2000.0` cm (diagonal of `14.64 m × 4.88 m` is `~1543 cm`).

---

## 6. How to Run the Project

1. **Terminal 1 — Start the Race Bridge:**
   ```powershell
   python ws_bridge.py
   ```
2. **Terminal 2 — Start the Web Control Desk:**
   ```powershell
   # Same PC:
   python manage.py runserver
   # Or accessible from other devices on Wi-Fi:
   python manage.py runserver 0.0.0.0:8000
   ```
   Open `http://127.0.0.1:8000/` (or `http://192.168.29.13:8000/`) in Chrome.
3. **Big Screen — Launch `XRace3D.exe`:**
   Double-click **`XRace3D.exe`** (inside the `XRace3D_Build` folder — keep the whole folder together!). Press `Alt + F4` to close.

*(For LAN / second PC: keep the bridge PC and display PC on the same Wi-Fi/Ethernet and allow TCP `8001` + UDP `4210`/`4211` in Windows Firewall.)*

---

## 7. Progress Checklist

### Done
- [x] Replaced 2D `<canvas>` with full **Three.js 3D viewport** in `tag_manager.html` (orbit/pan/zoom, camera presets, live car trails, floating labels, standings overlay, `ALIGN` calibration panel).
- [x] Fixed blown-out lighting from embedded FBX lights & darkened huge `60 m × 40 m` floor plane.
- [x] Added local `.fbx` serving (`/local-track-fbx/`) and CORS proxy (`/track-fbx-proxy/`) in Django.
- [x] Set up **Unity 6.7 LTS (`XRace3D`)** project with full-color track (`RaceTrack_V7_named.fbx` with 226 uniquely named materials).
- [x] Connected Unity to `ws_bridge.py` (`ws://192.168.29.13:8001/`) via `NativeWebSocket` (`RaceClient.cs`).
- [x] Built **`CameraController.cs`** (Unity 6 New Input System) with orbit, pan, fast zoom (`zoomSpeed = 0.18`), and presets `1`/`2`/`3`/`R`.
- [x] Updated **VPS Django backend** to auto-convert `.fbx` → `.glb` and return `track_glb_url`.
- [x] Wired dynamic **`load_track` / `track_changed`** pipeline across `ws_bridge.py`, `tag_manager.html` (`GLTFLoader`), and `RaceClient.cs` (`glTFast` + disk caching).
- [x] Unified `ANCHOR_POSITIONS_M` (in metres, matched to `14.64 m × 4.88 m`) in `ws_bridge.py` as the single source of truth; `tag_manager.html` reads anchors live over WebSocket.
- [x] Built standalone **`XRace3D.exe`** for Windows.

### Next Steps / Future Upgrades
- [ ] **Designer 3D track cleanup:** Export directly without Assimp, keeping named layers (`Track_Bottom`, `Track_Top`, `Track_Ramps`, `Barriers`, `Environment`) and embedded race markers (`SF_Gate`, `CP_01..N`) to replace CSV completely.
- [ ] **Measure real physical anchor positions:** Enter exact room measurements (in metres) into `ANCHOR_POSITIONS_M` in `ws_bridge.py` and verify alignment with `ALIGN` / `UWB -> 3D Alignment`.
- [ ] **True 3D height tracking (overpass vs. bottom deck):** Mount 6–8 anchors at staggered heights, add `z` to `ANCHOR_POSITIONS_M`, upgrade `Positioning.calculate()` in `ws_bridge.py` to 3D trilateration, and broadcast `car.z`.
- [ ] **Ethernet cable upgrade:** Switch anchors from Wi-Fi UDP to wired Ethernet UDP for zero jitter/drops (no changes needed in Three.js or Unity).
- [ ] **Unity polish:** Add a live Leaderboard / Lap Counter UI HUD, floating driver name labels above cars, and custom 3D RC car models.
