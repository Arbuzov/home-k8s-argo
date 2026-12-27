'use strict';

// Adapted from sequring/n8n-oidc at a559a47. See LICENSE.md.
const { readFileSync } = require('node:fs');
const { createRequire } = require('node:module');
const n8n = createRequire('/usr/local/lib/node_modules/n8n/package.json');

function services() {
  const { Container } = n8n('@n8n/di');
  const { PersonRepository } = n8n('@n8n/db');
  const { AuthService } = n8n('./dist/auth/auth.service.js');
  const { MfaService } = n8n('./dist/mfa/mfa.service.js');
  const people = Container.get(PersonRepository);
  const auth = Container.get(AuthService);
  const mfa = Container.get(MfaService);
  if (![people.findByEmailWithRole, auth.issueCookie, mfa.isMFAEnforced]
    .every(fn => typeof fn === 'function')) throw new Error('Incompatible n8n');
  return { people, auth, mfa };
}

function setup({ app }) {
  const allowed = process.env.SSO_OWNER_EMAIL?.trim().toLowerCase();
  if (!allowed) throw new Error('Missing owner');
  const { people, auth, mfa } = services();
  const identity = require('./identity.js');
  const script = readFileSync(__dirname + '/login.js', 'utf8');
  app.get('/assets/owner-login.js', (_req, res) => {
    res.set('Cache-Control', 'no-store').type('js').send(script);
  });

  function endpoint(handler) {
    return async (req, res) => {
      res.set({ 'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer' });
      try {
        await handler(req, res);
      } catch {
        console.warn('[owner-sso] Login refused or provider unavailable');
        if (!res.headersSent) res.redirect('/signin?ownerLoginError=1');
      }
    };
  }

  app.get('/auth/oidc/login', endpoint(identity.login));
  app.get('/auth/oidc/callback', endpoint(async (req, res) => {
    const email = await identity.verifiedEmail(req, res);
    if (typeof email !== 'string' || email.toLowerCase() !== allowed) {
      throw new Error('Unexpected identity');
    }
    const person = await people.findByEmailWithRole(allowed);
    if (!person || person.disabled || person.role?.slug !== 'global:owner' ||
        person.mfaEnabled || await mfa.isMFAEnforced()) {
      throw new Error('Local login required');
    }
    auth.issueCookie(res, person, false);
    res.redirect('/');
  }));
  console.info('[owner-sso] Login routes registered');
}

module.exports = {
  n8n: {
    ready: [async server => {
      try {
        setup(server);
      } catch {
        console.error('[owner-sso] SSO unavailable. Check the configuration and n8n version.');
      }
    }],
  },
};
