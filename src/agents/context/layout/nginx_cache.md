LS Nginx cache boundary

Repository: hs-core-layout-service-nginx. Reviewed revision:
42ed4c216fdc5955dc4d3a38f677c11c2eb70827. Sources: nginx/prod/nginx.conf,
nginx/prod/templates/layout_service_nginx.conf.template,
nginx/scripts/01-load-nginx-configs.sh and Dockerfile.

The startup script copies mounted /etc/configs/nginx configuration/template files
into the active OpenResty/Nginx locations. Root default.conf is not proof of the
production proxy config. Select the actual environment/mounted ConfigMap and image
before extrapolating the reviewed prod template to another environment or release.
The prod template points at layout-service-default in hs-core on its serving port;
that is checked-in upstream intent, not live routing proof.

The reviewed proxy enables GET caching. Its key includes method, Accept, country,
platform/platform-version, partner, cohort, proto version, degradation and request
URI including query string. Different dimensions or raw query URIs can produce
different entries. The template sets proxy_cache_valid for 200/400/404 to 10m;
actual behavior also depends on effective config, bypasses and response headers.
The inactive cleanup window is not the same as freshness TTL. Negative entries
can persist after an underlying layout/config issue is fixed.

X-bypass-cache-read=true skips lookup; X-bypass-cache-write=true skips cache writes.
Read bypass alone is not a purge and does not necessarily disable writing the
upstream response. Commons separately handles its in-memory read bypass and draft
request propagation. Verify every layer rather than assuming one header clears all
caches. The commented purge directive does not establish a working purge API.

Background update, cache locking and stale serving on errors/timeouts/updating and
selected 5xx are configured. A successful cached response can hide an unhealthy LS
upstream. X-HS-Layout-Cache-Status identifies proxy cache outcome when this layer is
actually reached; a PComp memory hit may not reach Nginx at all. Cache-key log text
is not necessarily a byte-for-byte rendering of the configured key expression.

The reviewed loggable map suppresses successful 200 access logs, so their absence
is not evidence of no traffic. /health is local, not an LS/DB end-to-end probe;
/metrics exposes Nginx statistics. /backup/upload invokes a script and is an
operational action, not a read-only health check or cache purge diagnostic.
