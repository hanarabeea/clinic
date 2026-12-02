from django.shortcuts import render


def permission_denied(request, exception=None):
    return render(request, "403.html", status=403)


# --- installing the site as an app on a phone (plan 15 §5.4) ------------------------------------------------------


def manifest(request):
    """The web app manifest: name, icons, colours. Public (the phone reads it before signing in); no clinic data."""
    from django.http import JsonResponse
    from django.templatetags.static import static

    data = {
        "name": "DigiClinic",
        "short_name": "DigiClinic",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "dir": "rtl",
        "lang": "ar",
        "background_color": "#ffffff",
        "theme_color": "#24131E",
        "icons": [
            {"src": static("img/app-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": static("img/app-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    resp = JsonResponse(data, json_dumps_params={"ensure_ascii": False})
    resp["Content-Type"] = "application/manifest+json"
    return resp


def service_worker(request):
    """Served from the root so it may cover the whole site; it caches nothing (static/sw.js)."""
    from django.contrib.staticfiles import finders
    from django.http import HttpResponse

    path = finders.find("sw.js")
    with open(path, encoding="utf-8") as fh:
        resp = HttpResponse(fh.read(), content_type="application/javascript")
    resp["Cache-Control"] = "no-cache"
    resp["Service-Worker-Allowed"] = "/"
    return resp
