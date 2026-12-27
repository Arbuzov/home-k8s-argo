"""Exercise the actual n8n image and sign-in page without a production account."""

import secrets
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from playwright.sync_api import Error, expect, sync_playwright

from provider import EDITOR, OWNER, provider

ROOT = Path(__file__).resolve().parents[1]
LANDING = ROOT / "landing"


def config(credentials):
    app = yaml.safe_load((ROOT / "application.yaml").read_text())
    values = yaml.safe_load(app["spec"]["source"]["helm"]["values"])
    image = values["image"]
    assert image["repository"] == "n8nio/n8n"
    main = values["main"]
    mount = next(m for m in main["extraVolumeMounts"] if m["name"] == "owner-sso")
    volume = next(v for v in main["extraVolumes"] if v["name"] == mount["name"])
    maps = yaml.safe_load((LANDING / "kustomization.yaml").read_text())["configMapGenerator"]
    files = next(m["files"] for m in maps if m["name"] == volume["configMap"]["name"])
    assert mount["readOnly"] and set(files) == {"hooks.js", "identity.js", "login.js"}
    env = {}
    for name, entry in main["extraEnv"].items():
        if name.startswith(("EXTERNAL_", "N8N_ADDITIONAL_NON_UI_ROUTES")):
            env[name] = entry["value"]
        ref = entry.get("valueFrom", {}).get("secretKeyRef")
        if ref and ref["name"] == "n8n-owner-sso":
            env[name] = credentials[ref["key"]]
    return f"{image['repository']}:{image['tag']}", mount["mountPath"], env


@contextmanager
def editor(credentials, tls, request):
    image, mount, env = config(credentials)
    print("Testing", image)
    env.update(
        N8N_LISTEN_ADDRESS="127.0.0.1", N8N_HOST="127.0.0.1", N8N_PROTOCOL="https",
        N8N_EDITOR_BASE_URL=EDITOR + "/", N8N_SSL_CERT="/tls/cert.pem",
        N8N_SSL_KEY="/tls/key.pem", NODE_EXTRA_CA_CERTS="/tls/cert.pem",
        N8N_DIAGNOSTICS_ENABLED="false", N8N_VERSION_NOTIFICATIONS_ENABLED="false",
        N8N_TEMPLATES_ENABLED="false", N8N_PERSONALIZATION_ENABLED="false",
    )
    name = "owner-login-" + secrets.token_hex(6)
    try:
        subprocess.run([
            "docker", "run", "-d", "--name", name, "--network=host",
            "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "-v", f"{tls}:/tls:ro", "-v", f"{LANDING}:{mount}:ro",
            *[f"--env={key}={value}" for key, value in env.items()], image,
        ], check=True)
        for _ in range(90):
            try:
                if request.get("/healthz/readiness", timeout=2000).ok:
                    break
            except Error:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("Test editor never became ready")
        yield
    except Exception:
        subprocess.run(["docker", "logs", "--tail", "60", name])
        raise
    finally:
        subprocess.run(["docker", "rm", "-fv", name])


def verify_session(request, owner_id):
    login = request.get("/rest/login")
    assert login.status == 200, f"Session lookup returned {login.status}"
    person = login.json()["data"]
    assert person["id"] == owner_id and person["email"] == OWNER
    assert request.get("/rest/workflows").status == 200


def check(browser, claims):
    def fresh():
        return browser.new_context(base_url=EDITOR, ignore_https_errors=True)

    password = secrets.token_hex(12) + "Aa9!"
    with fresh() as local:
        result = local.request.post("/rest/owner/setup", data={
            "email": OWNER, "firstName": "Test", "lastName": "Owner", "password": password,
        })
        assert result.ok, f"Owner setup returned {result.status}"
        owner_id = result.json()["data"]["id"]

    with fresh() as sso:
        assert sso.request.get("/rest/workflows").status == 401
        page = sso.new_page()
        page.goto("/signin")
        google = page.get_by_role("button", name="Sign in with Google", exact=True)
        expect(google).to_be_visible(timeout=20000)
        expect(page.locator('input[type="password"]')).to_be_visible()
        with page.expect_response(lambda r: "/auth/oidc/callback?" in r.url) as callback:
            google.click()
        assert callback.value.status == 302 and callback.value.headers["location"] == "/"
        verify_session(sso.request, owner_id)
        print("Google button, signed token, existing owner and workflow access OK")

    valid = claims.copy()
    for change in ({"sub": "other"}, {"email": "other@example.test"},
                   {"email_verified": False}, {"nonce": "wrong"}, {"aud": "another-client"}):
        claims.clear()
        claims.update(valid | change)
        with fresh() as rejected:
            response = rejected.request.get("/auth/oidc/login")
            assert response.url == EDITOR + "/signin?ownerLoginError=1", list(change)
            assert rejected.request.get("/rest/workflows").status == 401
        print("Rejected mismatch in", next(iter(change)))

    with fresh() as fallback:
        page = fallback.new_page()
        page.goto("/signin?showLogin=true")
        expect(page.locator('input[type="password"]')).to_be_visible(timeout=20000)
        expect(page.locator("#owner-sso")).to_have_count(0)
        response = fallback.request.post("/rest/login", data={
            "emailOrLdapLoginId": OWNER, "password": password,
        })
        assert response.ok, f"Password login returned {response.status}"
        verify_session(fallback.request, owner_id)
        print("Local password sign-in OK")


def main():
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        tls = Path(folder) / "tls"
        tls.mkdir()
        cert, key = tls / "cert.pem", tls / "key.pem"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
            "-keyout", key, "-out", cert,
        ], check=True, stderr=subprocess.DEVNULL)
        key.chmod(0o644)  # Readable by the container UID inside the private temp directory.
        request = pw.request.new_context(base_url=EDITOR, ignore_https_errors=True)
        with provider(cert, key) as (credentials, claims), editor(credentials, tls, request):
            with pw.chromium.launch() as browser:
                check(browser, claims)


if __name__ == "__main__":
    main()
