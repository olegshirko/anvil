#!/bin/sh
# go-install-retry.sh PKG[@VERSION]... — `go install` with a few retries.
#
# `go install pkg@version` queries the module proxy on every run (it resolves
# the package's module and its deprecation), and the self-hosted runner's
# path to the proxy occasionally resets connections. One reset must not fail
# the whole Release run, so transient failures are retried with backoff; a
# real failure (bad package, version) still exits non-zero after the retries.
set -u
attempt=1
while [ "$attempt" -le 4 ]; do
    if go install "$@"; then
        exit 0
    fi
    if [ "$attempt" -eq 4 ]; then
        exit 1
    fi
    echo "go install $*: attempt $attempt failed; retrying in $((attempt * 5))s" >&2
    sleep $((attempt * 5))
    attempt=$((attempt + 1))
done
