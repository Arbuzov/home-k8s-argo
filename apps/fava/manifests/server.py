from http.client import HTTPConnection, HTTPException
from os import environ
from pathlib import Path

from cheroot.wsgi import Server
from fava.application import create_app
from werkzeug.wrappers import Response


HOST = "dev.whitediver.keenetic.link"
OWNER = environ["OWNER_EMAIL"].strip().casefold()
PREFIX = "/fava"
LEDGER = Path("/ledger/finance.beancount")


def authorize(cookie):
    if not cookie:
        return 401
    conn = HTTPConnection("oauth2-proxy.mcp.svc.cluster.local", timeout=5)
    try:
        conn.request("GET", "/oauth2/auth", headers={
            "Cookie": cookie,
            "Host": "notes.whitediver.keenetic.link",
            "X-Forwarded-Proto": "https",
        })
        response = conn.getresponse()
        if response.status in (401, 403):
            return response.status
        if response.status not in (200, 202):
            return 503
        email = response.getheader("X-Auth-Request-Email", "").strip().casefold()
        return 200 if OWNER and email == OWNER else 403
    except (OSError, HTTPException, ValueError):
        return 503
    finally:
        conn.close()


def protect(app):
    def serve(env, start):
        path = env["PATH_INFO"]
        if path == "/healthz":
            return Response(status=204)(env, start)
        if path != PREFIX and not path.startswith(PREFIX + "/"):
            return Response(status=404)(env, start)
        status = authorize(env.get("HTTP_COOKIE"))
        if status != 200:
            return Response(status=status)(env, start)
        if env["REQUEST_METHOD"] not in ("GET", "HEAD"):
            return Response(status=405)(env, start)
        if path == PREFIX:
            return Response(status=302, headers={"Location": PREFIX + "/"})(env, start)
        for key in list(env):
            if key.startswith("HTTP_") and key not in ("HTTP_ACCEPT", "HTTP_ACCEPT_LANGUAGE"):
                del env[key]
        env.update(HTTP_HOST=HOST, SCRIPT_NAME=PREFIX, PATH_INFO=path[len(PREFIX):])
        env["wsgi.url_scheme"] = "https"

        def private(status, headers, exc_info=None):
            headers = [(k, v) for k, v in headers if k.lower() not in
                       ("cache-control", "set-cookie", "x-frame-options", "referrer-policy")]
            headers.extend([("Cache-Control", "private, no-store"),
                            ("Referrer-Policy", "no-referrer"),
                            ("X-Frame-Options", "DENY")])
            return start(status, headers, exc_info)

        return app(env, private)
    return serve


if __name__ == "__main__":
    if not OWNER or not LEDGER.stat().st_size:
        raise SystemExit("Missing owner or ledger")
    app = create_app([str(LEDGER)], read_only=True, poll_watcher=True)
    Server(("0.0.0.0", 8080), protect(app), numthreads=4).start()
