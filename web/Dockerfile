# syntax=docker/dockerfile:1
#
# ProofMesh console image (plan S8 / DAEMON-2 web half).
#
# The build context is a `proofmesh-web` checkout; this recipe lives in
# `proofmesh-daemon` and is passed with `--file`:
#
#   docker buildx build \
#     --file web/Dockerfile \
#     --build-arg WEB_COMMIT="$(git -C ../proofmesh-web rev-parse --short=12 HEAD)" \
#     --build-arg WEB_VERSION="0.0.0-local" \
#     --tag proofmesh-daemon:web-local \
#     ../proofmesh-web
#
# The same recipe publishes linux/amd64 and linux/arm64 from CI (see
# .github/workflows/images.yml).
#
# Release builds should pin immutable multi-arch manifest-list digests via:
#   docker buildx imagetools inspect node:22-alpine --format '{{.Manifest.Digest}}'
#   docker buildx imagetools inspect caddy:2-alpine --format '{{.Manifest.Digest}}'
# and pass:
#   --build-arg NODE_IMAGE=node:22-alpine@sha256:<digest>
#   --build-arg CADDY_IMAGE=caddy:2-alpine@sha256:<digest>

# PIN_BASE_DIGEST: replace default tags with @sha256:<multi-arch-digest> for release builds.
ARG NODE_IMAGE=node:22-alpine
ARG CADDY_IMAGE=caddy:2-alpine

FROM ${NODE_IMAGE} AS build
WORKDIR /src
# Lockfile first so the dependency layer is reused when only sources change.
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM ${CADDY_IMAGE} AS runtime

# Provenance travels in OCI labels instead of a manifest file (DAEMON-8).
ARG DAEMON_VERSION=dev
ARG WEB_VERSION=unknown
ARG WEB_COMMIT=unknown
LABEL org.opencontainers.image.title="ProofMesh console" \
      org.opencontainers.image.description="Static ProofMesh web console served by Caddy, /api reverse-proxied to the Host" \
      org.opencontainers.image.source="https://github.com/ProofMesh-org/proofmesh-web" \
      org.opencontainers.image.revision="${WEB_COMMIT}" \
      org.opencontainers.image.version="${WEB_VERSION}" \
      org.proofmesh.daemon.version="${DAEMON_VERSION}"

RUN addgroup -g 1000 -S caddy \
    && adduser -u 1000 -S -G caddy -h /srv -s /sbin/nologin caddy \
    && mkdir -p /tmp/caddy/config /tmp/caddy/data \
    && chown -R 1000:1000 /tmp/caddy

COPY --from=build --chown=1000:1000 /src/dist /srv

# One image serves every deployment: upstream addresses are configuration, not
# build inputs. Override with `-e PROOFMESH_UPSTREAM=…` /
# `-e PROOFMESH_VERIFIER_UPSTREAM=…` or compose env vars.
ENV XDG_CONFIG_HOME=/tmp/caddy/config \
    XDG_DATA_HOME=/tmp/caddy/data \
    PROOFMESH_UPSTREAM=host:8788 \
    PROOFMESH_VERIFIER_UPSTREAM=""

COPY --chmod=0555 <<'SH' /usr/local/bin/web-entrypoint.sh
#!/bin/sh
set -eu

mkdir -p /tmp/caddy/config /tmp/caddy/data

if [ -n "${PROOFMESH_VERIFIER_UPSTREAM:-}" ]; then
	if [ "$(printf '%s\n' "$PROOFMESH_VERIFIER_UPSTREAM" | wc -l)" -ne 1 ] \
		|| ! printf '%s\n' "$PROOFMESH_VERIFIER_UPSTREAM" | grep -Eq '^(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?):[0-9]{1,5}$'; then
		echo "invalid PROOFMESH_VERIFIER_UPSTREAM (expected single-line host:port)" >&2
		exit 2
	fi
	port="${PROOFMESH_VERIFIER_UPSTREAM##*:}"
	case "$port" in
		0*)
			echo "invalid PROOFMESH_VERIFIER_UPSTREAM port (must be 1-65535)" >&2
			exit 2
			;;
	esac
	if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
		echo "invalid PROOFMESH_VERIFIER_UPSTREAM port (must be 1-65535)" >&2
		exit 2
	fi
	cat <<'EOF' > /tmp/caddy/verifier-matchers.caddy
	@workerPost {
		path /v1/capacity /v1/resource-claim /v1/start /v1/decline /v1/claim /v1/payload /v1/runner-payload /v1/renew /v1/complete /v1/enroll /v1/draft/enroll /v1/draft/plan
		method POST
	}
	@workerNotPost {
		path /v1/capacity /v1/resource-claim /v1/start /v1/decline /v1/claim /v1/payload /v1/runner-payload /v1/renew /v1/complete /v1/enroll /v1/draft/enroll /v1/draft/plan
		not method POST
	}
EOF
	cat <<'EOF' > /tmp/caddy/verifier.caddy
	handle @workerPost {
		request_body {
			max_size 65536
		}
		reverse_proxy {$PROOFMESH_VERIFIER_UPSTREAM}
	}
	handle @workerNotPost {
		header Allow POST
		header Cache-Control "no-store"
		respond 405
	}
EOF
else
	cat <<'EOF' > /tmp/caddy/verifier-matchers.caddy
	@v1All path /v1 /v1/*
EOF
	cat <<'EOF' > /tmp/caddy/verifier.caddy
	handle @v1All {
		header Content-Type "application/json; charset=utf-8"
		header Cache-Control "no-store"
		respond `{"error":"verifier_not_configured"}` 404
	}
EOF
fi

exec caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
SH

# Console and Host share an origin, so the browser never needs CORS and the
# Host's __Host- cookies keep working. Caddy terminates nothing here (auto_https
# off): TLS and HSTS (Strict-Transport-Security) belong to the outer HTTPS edge
# in front of this container.
COPY --chmod=0444 <<'CADDY' /etc/caddy/Caddyfile
{
	admin off
	auto_https off
}

:8080 {
	root * /srv
	encode zstd gzip

	# Default upper bound matching pm-router /api/tasks (16 MiB); tighter
	# per-route caps apply to /mcp (4 MiB), /auth/* (64 KiB), and /v1/* (64 KiB).
	request_body {
		max_size 16777216
	}

	# Baseline hardening headers matching proofmesh-web/deploy/nginx.conf.example.
	# HSTS (Strict-Transport-Security) is intentionally set by the outer TLS edge
	# because this container serves plain HTTP on :8080 (auto_https off).
	header {
		X-Content-Type-Options "nosniff"
		X-Frame-Options "DENY"
		Referrer-Policy "strict-origin-when-cross-origin"
		Permissions-Policy "camera=(), microphone=(), geolocation=()"
		Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://github.com https://avatars.githubusercontent.com; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
		-Server
	}

	# All named matchers MUST be defined at site-block level in Caddy v2.
	@metrics path /metrics /metrics/*
	@internal path /internal /internal/*
	import /tmp/caddy/verifier-matchers.caddy
	@v1Other path /v1 /v1/*
	@mcp path /mcp
	@authEngine path /auth/github/start /auth/github/callback /auth/github/session /auth/github/logout /auth/github/device/start /auth/github/device/poll
	@accountPage {
		path /auth/github/account
		method GET
		header Accept *text/html*
	}
	@authOther path /auth /auth/*
	# Host-owned API and root installer redirects ONLY. Dead /client.pyz*,
	# /client-bundle.json, and /.well-known/* Host proxies are intentionally
	# omitted so static files are served from /srv or return 404 locally.
	@engine path /api/* /install.sh /install.ps1
	@spa path_regexp spa ^/(|welcome|monitor|admin|live|status|account(/tokens)?|notices(/[^/]+)?|(workbench|tasks)(/[^/]+)?|join(/form)?|projects(/[^/]+(/(work|deliveries)/[^/]+)?)?)/?$
	@static file
	@hashed path /assets/*
	@noStore path /index.html /bootstrap.js

	route {
		# Compose healthcheck and edge probes.
		respond /healthz 200

		# Never expose Host /metrics or loopback-only /internal/* publicly.
		respond @metrics 404
		respond @internal 404

		# All handle blocks below are strictly consecutive (mutually exclusive).
		# Worker-only verifier routes (12 POST paths incl. /v1/enroll & /v1/runner-payload)
		# when PROOFMESH_VERIFIER_UPSTREAM is configured, or JSON 404 when unset.
		import /tmp/caddy/verifier.caddy

		# Reject all remaining /v1/* paths (e.g. /v1/enqueue*, /v1/status, /v1/stats,
		# /v1/workers/unquarantine) with JSON 404 so they never reach the SPA.
		handle @v1Other {
			header Content-Type "application/json; charset=utf-8"
			header Cache-Control "no-store"
			respond `{"error":"not_found"}` 404
		}

		# MCP endpoint: 4 MiB body cap (pm-router/src/routes/mcp.rs:21).
		handle @mcp {
			request_body {
				max_size 4194304
			}
			reverse_proxy {$PROOFMESH_UPSTREAM}
		}

		# Auth endpoints (other than /auth/github/account): 64 KiB cap + no-store.
		handle @authEngine {
			header Cache-Control "no-store"
			request_body {
				max_size 65536
			}
			reverse_proxy {$PROOFMESH_UPSTREAM}
		}

		# Same-origin split on /auth/github/account:
		#   GET with Accept: *text/html* -> SPA /index.html (no-store + Vary: Accept)
		#   POST or non-HTML GET         -> Host upstream (64 KiB cap + no-store + Vary: Accept)
		handle @accountPage {
			route {
				header Cache-Control "no-store"
				header +Vary "Accept"
				rewrite * /index.html
				file_server
			}
		}
		handle /auth/github/account {
			header Cache-Control "no-store"
			header +Vary "Accept"
			request_body {
				max_size 65536
			}
			reverse_proxy {$PROOFMESH_UPSTREAM}
		}

		# Any other /auth/* path returns 404 with Cache-Control: no-store.
		handle @authOther {
			header Cache-Control "no-store"
			respond 404
		}

		# Remaining Host-owned paths (/api/*, /install.sh, /install.ps1).
		handle @engine {
			reverse_proxy {$PROOFMESH_UPSTREAM}
		}

		# Known SPA routes render /index.html with Cache-Control: no-store.
		handle @spa {
			route {
				rewrite * /index.html
				header Cache-Control "no-store"
				file_server
			}
		}

		# Existing static files (including /assets/*, /index.html, /bootstrap.js,
		# /robots.txt, /client/v3/*) are served directly from /srv.
		handle @static {
			header @hashed Cache-Control "public, max-age=31536000, immutable"
			header @noStore Cache-Control "no-store"
			file_server
		}

		# Unknown probes (e.g. /openapi.json, /.well-known/*, /deep/route) return 404.
		handle {
			respond 404
		}
	}
}
CADDY

USER 1000:1000

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
	CMD wget -q -O - http://127.0.0.1:8080/healthz >/dev/null || exit 1

ENTRYPOINT ["/usr/local/bin/web-entrypoint.sh"]
