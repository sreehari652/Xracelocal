from django.shortcuts import render
import json
import os
import urllib.request
from django.conf import settings
from django.http import JsonResponse, FileResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer


def tag_manager_page(request):
    return render(request, 'race/tag_manager.html')


def local_track_fbx(request):
    """Serve RaceTrack_V7_mockup.fbx (or the newest *.fbx) from the project root."""
    base_dir = str(settings.BASE_DIR)
    preferred = os.path.join(base_dir, 'RaceTrack_V7_mockup.fbx')
    target = preferred if os.path.isfile(preferred) else None
    if not target:
        candidates = [
            os.path.join(base_dir, f)
            for f in os.listdir(base_dir)
            if f.lower().endswith('.fbx') and os.path.isfile(os.path.join(base_dir, f))
        ]
        if candidates:
            target = max(candidates, key=os.path.getmtime)
    if not target:
        return HttpResponse('No .fbx track file found in project root.', status=404)
    resp = FileResponse(open(target, 'rb'), content_type='application/octet-stream')
    resp['Content-Disposition'] = f'inline; filename="{os.path.basename(target)}"'
    resp['Cache-Control'] = 'public, max-age=300'
    return resp


def track_fbx_proxy(request):
    """Proxy a remote .fbx download URL to bypass browser CORS restrictions."""
    url = (request.GET.get('url') or '').strip()
    if not url or not url.startswith(('https://xraceapi.zyberspace.in/', 'http://xraceapi.zyberspace.in/')):
        return HttpResponse('Invalid or disallowed URL.', status=400)
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'XRace-Local-Proxy/1.0'})
        with urllib.request.urlopen(req, timeout=60) as upstream:
            data = upstream.read()
        resp = HttpResponse(data, content_type='application/octet-stream')
        resp['Access-Control-Allow-Origin'] = '*'
        resp['Cache-Control'] = 'public, max-age=300'
        return resp
    except Exception as exc:
        return HttpResponse(f'Proxy error: {exc}', status=502)


# @csrf_exempt
# @require_http_methods(["POST"])
# def broadcast_screen(request):
#     """
#     POST /broadcast-screen/

#     Receives a ScreenData JSON payload from xrace_backend and
#     broadcasts it to every frontend connected to the race_track
#     WebSocket group (ws://localhost:<port>/ws/race/).

#     Expected body (JSON):
#     {
#         "displayScreen": "leaderboard" | "group" | ...,
#         "groupData":         { ... },
#         "leaderboardData":   { ... },
#         "playersData":       { ... },
#         "playersDetailsData": [ ... ],
#         "qualifyData":       { ... }
#     }
#     """
#     try:
#         data = json.loads(request.body)
#     except json.JSONDecodeError:
#         return JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)

#     channel_layer = get_channel_layer()
#     async_to_sync(channel_layer.group_send)(
#         "race_track",
#         {
#             "type": "broadcast_message",  # maps to RaceTrackConsumer.broadcast_message
#             "data": data,
#         }
#     )

#     return JsonResponse({"success": True, "message": "Broadcast sent to race_track group"})


# @csrf_exempt
# def broadcast_screen(request):
#     """
#     POST /broadcast-screen/

#     Receives a ScreenData JSON payload from xrace_backend and
#     broadcasts it to every frontend connected to the race_track
#     WebSocket group (ws://localhost:<port>/ws/race/).

#     Expected body (JSON):
#     {
#         "displayScreen": "leaderboard" | "group" | ...,
#         "groupData":         { ... },
#         "leaderboardData":   { ... },
#         "playersData":       { ... },
#         "playersDetailsData": [ ... ],
#         "qualifyData":       { ... }
#     }
#     """
#     # ── Handle CORS Preflight ─────────────────────────────────────────
#     if request.method == "OPTIONS":
#         response = JsonResponse({})
#         response["Access-Control-Allow-Origin"] = "*"
#         response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
#         response["Access-Control-Allow-Headers"] = "Content-Type, X-CSRFToken"
#         return response

#     if request.method != "POST":
#         return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

#     # ── Parse Body ───────────────────────────────────────────────────
#     try:
#         data = json.loads(request.body)
#     except json.JSONDecodeError:
#         return JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)

#     if not data:
#         return JsonResponse({"success": False, "error": "Empty payload"}, status=400)

#     # ── Broadcast via Channel Layer ──────────────────────────────────
#     try:
#         channel_layer = get_channel_layer()
#         async_to_sync(channel_layer.group_send)(
#             "screen_updates",
#             {
#                 "type": "screen_update",
#                 "payload": data,
#             }
#         )
#     except Exception as e:
#         print(f"[broadcast_screen] Channel layer error: {e}")
#         response = JsonResponse({"success": False, "error": f"Channel layer error: {str(e)}"}, status=500)
#         response["Access-Control-Allow-Origin"] = "*"
#         return response

#     # ── Success ──────────────────────────────────────────────────────
#     response = JsonResponse({
#         "success": True,
#         "message": "Broadcast sent to race_track group",
#         "screen": data.get("displayScreen", "unknown"),
#     })
#     response["Access-Control-Allow-Origin"] = "*"
#     return response


import json
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from django.core.cache import cache  # <-- Added import for caching

@csrf_exempt
def broadcast_screen(request):
    """
    POST /broadcast-screen/

    Receives a ScreenData JSON payload from xrace_backend and
    broadcasts it to every frontend connected to the race_track
    WebSocket group (ws://localhost:<port>/ws/race/).
    
    It also saves the payload to the Django cache so that if a user 
    refreshes the page, the WebSocket consumer can immediately send 
    them the current screen data upon reconnection.
    """
    # ── Handle CORS Preflight ─────────────────────────────────────────
    if request.method == "OPTIONS":
        response = JsonResponse({})
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response["Access-Control-Allow-Headers"] = "Content-Type, X-CSRFToken"
        return response

    if request.method != "POST":
        return JsonResponse({"success": False, "error": "Method not allowed"}, status=405)

    # ── Parse Body ───────────────────────────────────────────────────
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid JSON"}, status=400)

    if not data:
        return JsonResponse({"success": False, "error": "Empty payload"}, status=400)

    # ── Save to Cache for Reconnections ───────────────────────────────
    # We save the screen data here. timeout=None means it will stay in the 
    # cache indefinitely until it is overwritten by the next broadcast.
    try:
        cache.set('current_live_screen', data, timeout=None)
    except Exception as e:
        print(f"[broadcast_screen] Warning: Could not save to cache: {e}")

    # ── Broadcast via Channel Layer ──────────────────────────────────
    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            "screen_updates",
            {
                "type": "screen_update",
                "payload": data,
            }
        )
    except Exception as e:
        print(f"[broadcast_screen] Channel layer error: {e}")
        response = JsonResponse({"success": False, "error": f"Channel layer error: {str(e)}"}, status=500)
        response["Access-Control-Allow-Origin"] = "*"
        return response

    # ── Success ──────────────────────────────────────────────────────
    response = JsonResponse({
        "success": True,
        "message": "Broadcast sent to race_track group",
        "screen": data.get("displayScreen", "unknown"),
    })
    response["Access-Control-Allow-Origin"] = "*"
    return response




