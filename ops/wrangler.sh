#!/bin/zsh
# Cloudflare's wrangler at one exact version: ops/wrangler.sh <its arguments>, from the folder of the Worker.
#
# ops/wrangler/package-lock.json fixes wrangler and all it needs, each with its checksum; npm refuses anything else. The
# first use after the lock file changes installs into ~/.cache/deals-wrangler/<hash of the lock>, without the Cloudflare
# token in npm's environment and without running the packages' install scripts. To update: change the version in
# ops/wrangler/package.json, `npm install --package-lock-only --ignore-scripts` there, review the lock's diff, ship it.
set -eu
src="${0:A:h}/wrangler"
dir="${WRANGLER_CACHE:-$HOME/.cache/deals-wrangler}/$(shasum -a 256 < "$src/package-lock.json" | cut -c1-16)"
if [[ ! -e "$dir/installed" ]]; then
  mkdir -p "$dir"
  cp "$src/package.json" "$src/package-lock.json" "$dir/"
  (cd "$dir" && env -u CLOUDFLARE_API_TOKEN npm ci --ignore-scripts --no-audit --no-fund >&2)
  touch "$dir/installed"
fi
exec "$dir/node_modules/.bin/wrangler" "$@"
