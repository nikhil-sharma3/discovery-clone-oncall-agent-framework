Request decisions and headers

Entry: `um-token-validator/app/auth/ext_auth.go`: `Check`, `BuildBlockResponse`,
`BuildAllowResponse`, `AuthCheckOKResponse`, `callAuthCheckDeniedResponse`.

Distinguish three outcomes:
1. `pipelineResult.IsAllowed=false`: Check returns a direct denial. Error mapping
   can produce HTTP 400, 401 or 429 with corresponding gRPC status. Inspect the
   mapped error code rather than assuming every denied request is HTTP 403.
2. An allowed ext_authz result can still carry `forwardBlock=true`: selected auth
   failures and enforcement blocks become Passport `Header.AuthData` for downstream
   handling. An Envoy allow/HTTP 200 alone does not prove user authorization succeeded.
3. Start degradation/redirect logic can return HTTP 444 when applicable. Check
   host/path, platform/app version, country, tenant, rollout and cache-intent branches
   in `IsRedirectRequired`; 444 is not automatically token validation failure.

Compare `IsForceBlocked`, `EnforceCheckInfo`, `ErrDetails`, Passport AuthData and
request/response header mutations. Cache intent bypasses portions of auth error
forwarding. Advisory notifications are separate from hard blocks and use distinct
Redis namespaces; eligible responses can publish an asynchronous unblock event.

Auth Gateway forwards encoded `X-HS-Passport`. Refresh success may return the new
user token and user-info headers. Forwarded blocks clear ProxyState; request header
stripping and limited Passport generation also depend on configuration. Trace the
specific response branch before concluding that a missing header is an Enrich issue.
