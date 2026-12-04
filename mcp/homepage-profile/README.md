# Homepage account avatar

Homepage's existing logo widget requests `/profile/avatar` on the same
`homepage.whitediver.keenetic.link` origin. This small nginx service owns only that
exact Ingress path; the dashboard and its other paths stay in the existing Homepage
instance. No additional public hostname or Google callback is needed.

The service independently verifies the browser's Google cookie with oauth2-proxy,
then selects the avatar using the email in the **auth response**. Client identity
headers are ignored. Failed auth denies access; an authenticated but unmapped
account receives 403, never another person's photo. Browser cookies and Authorization
are stripped before contacting the image host. HTTPS certificates are verified,
with a verification depth of 3 to accommodate the image hosts' certificate chains
(nginx's default depth of 1 failed against the current GitHub chain in testing).
Authentication is enforced in this service. The image Ingress does not redirect to
Google on expiry: it returns 401 instead of an HTML login page. Homepage's root
Ingress continues to handle the normal interactive Google login.

Create `mcp/homepage-profile-users` out-of-band before syncing. The `avatars.map`
key contains quoted nginx map entries:

```nginx
"member@example.org" "https://image-host.example/avatar.png";
```

Only the operator controls these URLs. Use confirmed accounts and trusted HTTPS
image hosts. Serge retains his current GitHub avatar. Evgenia's URL was read from
her Google Contacts entry with source type `PROFILE`, following the user's choice
of her Google-account avatar. The photo URL stays outside this public repository.
Refresh this mapping when the Google photo changes; this does not continuously
synchronize Google profile changes. Restart `homepage-profile` after a Secret change.
Chart 5.3.0 checksums ConfigMap changes, which roll the Deployment automatically.

Protected image responses use `private, no-store`, `Vary: Cookie`, and no ETag or
Last-Modified. Conditional validators are stripped upstream, so account changes
cannot reuse another account's cached image. The browser requests the image directly:
Homepage v2.8.0's `next/image` has `unoptimized: true` (confirmed in source and live
runtime), so no shared Next.js image-optimizer cache sits between it and this endpoint.
The service has no note mounts or Google access-token forwarding.
