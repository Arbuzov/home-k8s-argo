'use strict';

const n8n = require('node:module').createRequire('/usr/local/lib/node_modules/n8n/package.json');
const oidc = n8n('openid-client');
const { OIDC_ISSUER_URL, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, OIDC_OWNER_SUB } = process.env;
const callback = new URL('/auth/oidc/callback', process.env.N8N_EDITOR_BASE_URL);
const issuer = new URL(OIDC_ISSUER_URL);
if (!OIDC_CLIENT_ID || !OIDC_CLIENT_SECRET || !OIDC_OWNER_SUB ||
    issuer.protocol !== 'https:' || callback.protocol !== 'https:') {
  throw new Error('Incomplete OIDC configuration');
}

let discovery;
function provider() {
  discovery ??= oidc.discovery(issuer, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, undefined, {
    execute: [oidc.enableNonRepudiationChecks],
    timeout: 8,
  }).catch(error => {
    discovery = undefined;
    throw error;
  });
  return discovery;
}

// One editor process. Restarting it invalidates only unfinished logins.
const pending = new Map();
const lifetime = 5 * 60 * 1000;
const cookieName = '__Host-n8n-owner-login';
const cookie = { path: '/', secure: true, httpOnly: true, sameSite: 'lax' };

exports.login = async (_req, res) => {
  const config = await provider();
  const state = oidc.randomState();
  const nonce = oidc.randomNonce();
  const verifier = oidc.randomPKCECodeVerifier();
  const url = oidc.buildAuthorizationUrl(config, {
    response_type: 'code',
    redirect_uri: callback.href,
    scope: 'openid email',
    state,
    nonce,
    code_challenge: await oidc.calculatePKCECodeChallenge(verifier),
    code_challenge_method: 'S256',
  });
  const key = oidc.randomState();
  for (const [id, flow] of pending) {
    if (flow.expires <= Date.now()) pending.delete(id);
  }
  if (pending.size >= 128) pending.delete(pending.keys().next().value);
  pending.set(key, { state, nonce, verifier, expires: Date.now() + lifetime });
  res.cookie(cookieName, key, { ...cookie, maxAge: lifetime });
  res.redirect(url.href);
};

exports.verifiedEmail = async (req, res) => {
  const key = req.cookies?.[cookieName];
  const flow = pending.get(key);
  pending.delete(key);
  res.clearCookie(cookieName, cookie);
  if (!flow || flow.expires <= Date.now()) throw new Error('Unknown login');
  const url = new URL(callback);
  url.search = new URL(req.originalUrl, callback).search;
  const tokens = await oidc.authorizationCodeGrant(await provider(), url, {
    expectedState: flow.state,
    expectedNonce: flow.nonce,
    pkceCodeVerifier: flow.verifier,
    idTokenExpected: true,
  });
  const claims = tokens.claims();
  if (claims?.sub !== OIDC_OWNER_SUB || claims.email_verified !== true ||
      (claims.azp !== undefined && claims.azp !== OIDC_CLIENT_ID)) {
    throw new Error('Unverified owner');
  }
  return claims.email;
};
