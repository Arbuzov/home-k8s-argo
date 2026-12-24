"""Only an authenticated n8n trigger is accepted. No mail content on the wire to n8n."""

import base64
import email
import email.policy
from email.utils import parseaddr
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import threading
from urllib.error import HTTPError
from time import monotonic
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cheroot.wsgi import Server
from werkzeug.wrappers import Request as WebRequest, Response
from formats import check, Review, digest, html_text
from journal import Ledger

STATE = Path("/state")
CREDENTIAL = Path("/gmail/oauth.json")
SOURCES = Path("/sources/config.json")
KEY = Path("/trigger/key")
BASE = Path("/base/finance.beancount")
LOCK = threading.Lock()
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


def load():
    return Ledger(BASE.read_text(), json.loads(SOURCES.read_bytes()), STATE)


def fetch(request):
    with urlopen(request, timeout=16) as response:
        data = response.read(18000001)
        check(len(data) <= 18000000, "oversize")
        return json.loads(data)


class Gmail:
    def __init__(self, config, expected):
        form = {k: config[k] for k in ("client_id", "client_secret", "refresh_token")}
        form["grant_type"] = "refresh_token"
        data = fetch(
            Request(
                "https://oauth2.googleapis.com/token", data=urlencode(form).encode()
            )
        )
        check(set(data["scope"].split()) == {SCOPE}, "scope")
        self.auth = "Bearer " + data["access_token"]
        check(
            self.get("profile")["emailAddress"].casefold() == expected.casefold(),
            "profile",
        )

    def get(self, path, **params):
        return fetch(
            Request(
                "https://gmail.googleapis.com/gmail/v1/users/me/"
                + path
                + "?"
                + urlencode(params),
                headers={"Authorization": self.auth},
            )
        )

    def ids(self, query):
        params = dict(q=query, maxResults=500)
        while True:
            page = self.get("messages", **params)
            for row in page.get("messages", []):
                yield row["id"]
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]

    def message(self, uid):
        check(re.fullmatch("[a-f0-9]+", uid), "message-id")
        raw = self.get("messages/" + uid, format="raw")["raw"]
        return email.message_from_bytes(
            base64.urlsafe_b64decode(raw + "==="), policy=email.policy.default
        )


def gmail_auth(msg):
    hops = msg.get_all("Received", [])
    check(
        sum(bool(re.search(r"\bby\s+mx\.google\.com\b", str(h), re.I)) for h in hops)
        == 1,
        "sender-verification",
    )
    results = [
        str(h).strip()
        for h in msg.get_all("Authentication-Results", [])
        if str(h).strip().lower().startswith("mx.google.com;")
    ]
    check(
        len(results) == 1 and len(msg.get_all("From", [])) == 1, "sender-verification"
    )
    edge = False
    previous = ""
    for name, value in msg.items():
        if name.lower() == "received" and re.search(
            r"\bby\s+mx\.google\.com\b", str(value), re.I
        ):
            check(previous == "return-path", "sender-verification")
            edge = True
        elif edge and name.lower() != "received-spf":
            check(
                name.lower() == "authentication-results"
                and str(value).strip() == results[0],
                "sender-verification",
            )
            return results[0]
        previous = name.lower()
    raise Review("sender-verification")


def process(ledger, msg, ref):
    auth = gmail_auth(msg)
    address = parseaddr(str(msg["From"]))[1].casefold()
    domain = address.rpartition("@")[2]
    sources = ledger.sources
    check(address in sources["banks"] or domain in sources["ofd"], "sender")
    check(
        re.search(
            r"\bdkim=pass\b[^;]*?header\.(?:i|d)=(?:[^;\s]*@)?(?:[\w-]+\.)*"
            + re.escape(domain)
            + r"(?=\s|;|$)",
            auth,
            re.I,
        )
        or re.search(
            r"\bdmarc=pass\b[^;]*?header\.from=" + re.escape(domain) + r"(?=\s|;|$)",
            auth,
            re.I,
        )
        or (
            domain in sources["ofd"]
            and re.search(
                r"\bspf=pass\b[^;]*?\bsmtp\.mailfrom=[^;\s]+@"
                + re.escape(domain)
                + r"(?=\s|;|$)",
                auth,
                re.I,
            )
        ),
        "sender-verification",
    )
    if domain in sources["ofd"]:
        part = msg.get_body(preferencelist=("html", "plain"))
        check(part, "missing-body")
        text = part.get_content()
        check(len(text) < 3500000, "oversize")
        if part.get_content_type() == "text/html":
            text = html_text(text)
        return ledger.ticket(text)
    results = []
    for i, part in enumerate(msg.walk()):
        if not (part.get_filename() or "").lower().endswith((".pdf", ".csv", ".xlsx")):
            continue
        data = part.get_payload(decode=True)
        try:
            check(data and len(data) < 8000000, "oversize")
            result = ledger.document(data)
        except Exception as e:
            result = str(e) if isinstance(e, Review) else "unsupported-document"
            ledger.state["review"][f"{ref}-{i}"] = result
        results.append(result)
    check(results, "no-statement")
    return ",".join(results)


def synchronize(ledger, gmail):
    state = ledger.state
    now = datetime.now(timezone.utc)
    query = (
        "{"
        + " ".join("from:" + x for x in ledger.sources["banks"] + ledger.sources["ofd"])
        + "}"
    )
    after = state.get("checkpoint", ledger.sources["since"])
    todo = {}
    deadline = monotonic() + 150
    listed = True
    for mid in gmail.ids(query + " after:" + str(after)):
        if monotonic() > deadline or len(todo) >= 40:
            listed = False
            break
        if digest(mid) not in state["mail"]:
            todo[mid] = None
    done = 0
    for mid in todo:
        if monotonic() > deadline:
            break
        ref = digest(mid)
        try:
            msg = gmail.message(mid)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            state["review"][ref] = state["mail"][ref] = "removed-message"
            done += 1
            continue
        except Review as exc:
            if str(exc) != "oversize":
                raise
            state["review"][ref] = state["mail"][ref] = "oversize"
            done += 1
            continue
        try:
            result = process(ledger, msg, ref)
        except Review as exc:
            result = str(exc)
            if result != "advance":
                state["review"][ref] = result
        except (ValueError, UnicodeError, IndexError, LookupError):
            result = "unsupported-format"
            state["review"][ref] = result
        state["mail"][ref] = result
        done += 1
    state["sync"] = now.isoformat(timespec="seconds")
    if listed and done == len(todo):
        state["checkpoint"] = int(now.timestamp()) - 7 * 86400
    return dict(
        ok=True,
        processed=done,
        pending=len(todo) - done,
        more=not listed,
        **ledger.publish(),
    )


@WebRequest.application
def handler(req):
    if req.path != "/sync" or req.method != "POST":
        return Response(status=404)
    key = KEY.read_bytes().strip()
    if not key or not hmac.compare_digest(
        req.headers.get("X-Fava-Trigger", "").encode(), key
    ):
        return Response(status=403)
    if not LOCK.acquire(blocking=False):
        return Response(status=409)
    try:
        if not CREDENTIAL.exists():
            print("Sync paused: Gmail authorization required", flush=True)
            return Response(
                '{"error":"gmail_authorization_required"}',
                status=503,
                mimetype="application/json",
            )
        ledger = load()
        gmail = Gmail(json.loads(CREDENTIAL.read_bytes()), ledger.sources["owner"])
        result = synchronize(ledger, gmail)
        print("Sync complete", json.dumps(result), flush=True)
        return Response(json.dumps(result), mimetype="application/json")
    except Exception as e:
        print(
            "Sync failed:",
            type(e).__name__,
            str(e) if isinstance(e, Review) else "",
            flush=True,
        )
        return Response(
            '{"error":"sync_failed"}', status=503, mimetype="application/json"
        )
    finally:
        LOCK.release()


if __name__ == "__main__":
    load().publish()
    Server(("0.0.0.0", 8081), handler, numthreads=2).start()
