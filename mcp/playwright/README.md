# Playwright MCP — staged public website reader

This is an intentionally inactive GitOps deployment (`replicas: 0`). Do not enable it before the checks below. No Ingress, no persistent browser profile, no service account token or host mounts. Official multi-architecture Microsoft image v0.0.86, pinned by digest (ARM64 checked against MCR).

## Why the extra isolation?

The home cluster runs Flannel without a NetworkPolicy controller. The NetworkPolicy in this directory is defense in depth only, not a security boundary on this cluster. A NET_ADMIN-only init container sets fail-closed IPv4 and IPv6 OUTPUT filtering **in the pod network namespace**. No host networking. Only public IPv4 TCP/443 and DNS via the cluster resolver are permitted; private, loopback, link-local, CGNAT, multicast and reserved IPv4 destinations are rejected. IPv6 outbound is denied. Only proxy UID 1001 can initiate a connection to the MCP process on loopback. The official browser image runs Chromium without its own sandbox, so do not use this for hostile multi-tenant workloads; the pod restriction is defense in depth, not a VM boundary.

The proxy requires a distinct upstream bearer secret and admits only MCP protocol handshake/list operations and `browser_navigate` with a public HTTPS hostname and no userinfo/query/fragment/port; it limits concurrent navigation to one. Browser process has no access to the proxy secret. Browser profile is ephemeral; WebMCP, file operations, arbitrary code execution, and browser interactions through MCP are not exposed by the proxy. A private MCP tool list upstream may contain other tool names but the proxy rejects calls to them and LiteLLM must also filter discovery.

## Before activation

1. Check actual available RAM, scheduling capacity and free image storage on kube-master. The browser requests 384 MiB and is limited to 896 MiB plus proxy 96 MiB. This is a pilot, one replica only. Pinning to master is intentional because small ARM nodes lack memory and worker-3 is currently pressured. Revisit placement before production.
2. Create a dedicated random upstream credential (at least 32 characters) through the normal out-of-band secret workflow. Put the identical value in Secret `mcp/playwright-mcp-auth`, key `token`, and in existing Secret `litellm/litellm-env-secret`, key `PLAYWRIGHT_MCP_TOKEN`. Do not commit or print the value; do not overwrite other keys in the existing secret. This upstream credential is distinct from the n8n virtual API key.
3. Temporarily enable a single replica using a reviewable Git commit. Verify init status, startup, ARM64 browser execution, gateway-facing auth and public HTTPS navigation; verify a safe test endpoint on a private IP, link-local and loopback cannot be reached (including a public test URL redirecting there), and verify the proxy rejects forbidden tools and invalid URLs. Test DNS and all relevant public egress routes. Test browser cleanup/memory and repeated calls. Roll back to zero replicas on any failure.
4. Only after the negative and positive tests pass, add this entry under existing `proxy_config.mcp_servers` in `ai/litellm/application.yaml`:

```yaml
playwright:
  server_id: "playwright-public"
  url: "http://playwright-mcp.mcp.svc.cluster.local:8931/mcp"
  transport: "http"
  auth_type: "bearer_token"
  auth_value: "os.environ/PLAYWRIGHT_MCP_TOKEN"
  description: "Isolated public HTTPS page reader (Playwright)"
  allow_all_keys: false
  allowed_tools:
    - browser_navigate
  allowed_params:
    browser_navigate:
      - url
```

Do not change existing MCP ACLs or general settings globally. Verify the actual installed LiteLLM behavior for keys without explicit MCP ACLs (some versions inherit open access). Grant the server explicitly to a dedicated n8n key and test that an unrelated key is denied. If deny-by-default cannot be achieved without modifying all existing MCP grants, keep gateway registration disabled until this is addressed. Verify the existing `NO_PROXY` covers .svc.cluster.local. LiteLLM must pick up the secret environment variable; plan a controlled rollout if needed. No public direct browser endpoint.

## n8n

Use standalone **MCP Client** node (not AI Agent / MCP Client Tool), Streamable HTTP, gateway endpoint `http://litellm.litellm.svc.cluster.local:4000/playwright/mcp` (or the gateway's externally accessible URL for approved clients). Configure a dedicated credential with the LiteLLM virtual key, not the upstream token. Discover the exact tool name with tools/list; select the gateway's namespaced browser_navigate tool. Pass JSON arguments `{"url": "<validated input URL>"}`. Timeout initially 60000 ms, process landing pages sequentially. Normalize MCP content text, page URL/status/error, and trim it before the existing Prepare AI request node; an error/no readable content must be explicit. A single navigate returns the rendered accessibility snapshot, so no dependency on session state across calls. Preserve current calculation and XLSX nodes. Do not use browser navigation to circumvent explicit legal/access restrictions by a target site.

Roll back: unpublish gateway entry, remove grant, switch n8n back, scale deployment to zero via Git. Test before publication.
