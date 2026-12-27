'use strict';

const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const { test } = require('node:test');
const { setImmediate } = require('node:timers/promises');

test('an unavailable provider leaves the password form untouched', async () => {
  delete process.env.SSO_OWNER_EMAIL;
  const routes = new Map();
  const app = { get: (path, fn) => routes.set(path, fn) };
  await require('../landing/hooks.js').n8n.ready[0]({ app });
  assert.deepEqual([...routes.keys()], ['/assets/owner-login.js']);
  let script;
  routes.get('/assets/owner-login.js')({}, {
    set() { return this; },
    type() { return this; },
    send(value) { script = value; },
  });
  assert.equal(script, '');
});

test('concurrent login attempts keep independent browser bindings', async t => {
  Object.assign(process.env, {
    N8N_EDITOR_BASE_URL: 'https://editor.example.test',
    OIDC_ISSUER_URL: 'https://id.example.test',
    OIDC_CLIENT_ID: 'client', OIDC_CLIENT_SECRET: 'test', OIDC_OWNER_SUB: 'owner',
  });
  const oidc = {
    discovery: async () => ({}),
    randomState: randomUUID, randomNonce: randomUUID, randomPKCECodeVerifier: randomUUID,
    calculatePKCECodeChallenge: async () => setImmediate('challenge'),
    buildAuthorizationUrl: (_, { state }) => new URL('https://id.example.test/?state=' + state),
    authorizationCodeGrant: async (_, url, checks) => {
      assert.equal(checks.expectedState, url.searchParams.get('state'));
      return { claims: () => ({ sub: 'owner', email_verified: true, email: 'owner@example.test' }) };
    },
  };
  const loader = t.mock.method(require('node:module'), 'createRequire', () => () => oidc);
  const identity = require('../landing/identity.js');
  loader.mock.restore();
  const cookies = {};
  const res = {
    cookie(key, value) { cookies[key] = value; },
    clearCookie(key) { delete cookies[key]; },
    redirect(url) { this.location = url; },
    set() { return this; },
    status(code) { this.code = code; return this; },
    send() {},
  };
  async function start(response = res) {
    await identity.login({}, response);
    if (response.code === 429) return;
    return { cookies, originalUrl: '/auth/oidc/callback' + new URL(response.location).search };
  }
  const [first, second] = await Promise.all([start({ ...res }), start({ ...res })]);
  assert.notEqual(first.originalUrl, second.originalUrl);
  assert.equal(Object.keys(cookies).length, 2);
  await assert.rejects(identity.verifiedEmail({ ...first, cookies: {} }, res));
  assert.equal(await identity.verifiedEmail(second, res), 'owner@example.test');
  assert.equal(await identity.verifiedEmail(first, res), 'owner@example.test');
  await assert.rejects(identity.verifiedEmail(first, res));
  assert.equal(Object.keys(cookies).length, 0);

  const oldest = await start();
  for (let i = 1; i < 128; i++) await start();
  assert.equal(res.code, undefined);
  await start();
  assert.equal(res.code, 429);
  assert.equal(await identity.verifiedEmail(oldest, res), 'owner@example.test');
});
