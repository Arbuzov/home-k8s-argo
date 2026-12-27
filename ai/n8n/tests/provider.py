"""Loopback-only OIDC issuer for the disposable n8n editor."""

import base64
import hashlib
import secrets
import ssl
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

EDITOR = "https://127.0.0.1:5678"
CALLBACK = EDITOR + "/auth/oidc/callback"
OWNER = "owner@example.test"


@contextmanager
def provider(cert, key):
    client = "test-client"
    secret = secrets.token_urlsafe()
    signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signer.public_key(), as_dict=True)
    codes = {}
    claims = {"sub": "owner", "email": OWNER, "email_verified": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, **body):
            import json
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/.well-known/openid-configuration":
                return self.respond(
                    issuer=issuer, authorization_endpoint=issuer + "/authorize",
                    token_endpoint=issuer + "/token", jwks_uri=issuer + "/keys",
                    response_types_supported=["code"], subject_types_supported=["public"],
                    id_token_signing_alg_values_supported=["RS256"],
                    code_challenge_methods_supported=["S256"],
                )
            if url.path == "/keys":
                return self.respond(keys=[dict(jwk, kid="test", use="sig", alg="RS256")])
            if url.path != "/authorize":
                return self.send_error(404)
            params = dict(parse_qsl(url.query))
            expected = dict(client_id=client, redirect_uri=CALLBACK, scope="openid email",
                            response_type="code", code_challenge_method="S256")
            if not (expected.items() <= params.items() and
                    all(params.get(k) for k in ("nonce", "state", "code_challenge"))):
                return self.send_error(400)
            code = secrets.token_urlsafe()
            codes[code] = params
            self.send_response(302)
            self.send_header("Location", CALLBACK + "?" + urlencode(dict(code=code, state=params["state"])))
            self.end_headers()

        def do_POST(self):
            form = dict(parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
            auth = base64.b64encode(f"{client}:{secret}".encode()).decode()
            authenticated = (self.headers.get("Authorization") == "Basic " + auth or
                             (form.get("client_id"), form.get("client_secret")) == (client, secret))
            params = codes.pop(form.get("code"), None)
            digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
            if (self.path != "/token" or not authenticated or not params or
                    form.get("grant_type") != "authorization_code" or
                    form.get("redirect_uri") != CALLBACK or challenge != params["code_challenge"]):
                return self.send_error(400)
            now = int(time.time())
            token = jwt.encode(
                dict(iss=issuer, aud=client, iat=now, exp=now + 120, nonce=params["nonce"]) | claims,
                signer, algorithm="RS256", headers={"kid": "test"},
            )
            self.respond(id_token=token, access_token=secrets.token_urlsafe(), token_type="Bearer")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        issuer = f"https://127.0.0.1:{server.server_port}"
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield {"issuer": issuer, "client-id": client, "client-secret": secret,
                   "owner-sub": claims["sub"], "owner-email": OWNER}, claims
        finally:
            server.shutdown()
