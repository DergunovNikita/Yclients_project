#!/usr/bin/env bash
# Publishes a frontend build as a release of the nginx-served site. The build arrives on stdin as a gzipped tar.
# Usage: publish-frontend.sh WEB_ROOT RELEASE PROJECT_DIR   (RELEASE is "<UTC time>-<short sha>", chosen by CI)
set -euo pipefail
umask 022

web_root="$1"
release="$2"
project_dir="$3"
keep=5
partial="$web_root/releases/.incoming-$release"
target="$web_root/releases/$release"

# A VM that was never set up for serving the site has no web root; creating it here would hide that.
if [ ! -d "$web_root" ]; then
  echo "::notice::No web root on the VM; frontend release skipped."
  # The sender is still writing the build into the pipe; leaving it unread would fail the sender's side of the pipe.
  cat >/dev/null
  exit 0
fi

# Unpacked into a dot-directory that rotation and nginx never look at; it becomes a release only whole.
rm -rf "$partial"
mkdir -p "$partial"
tar -xzf - -C "$partial"
[ -f "$partial/index.html" ] || { echo "Release has no index.html" >&2; exit 1; }
chmod -R a+rX "$partial"
mv "$partial" "$target"
# Atomic switch: nginx resolves the symlink per request, so no reload and no half-copied state.
ln -sfn "releases/$release" "$web_root/current.new"
mv -Tf "$web_root/current.new" "$web_root/current"
# Runs are serialised by the workflow's concurrency group, so leftovers of failed uploads are nobody's.
rm -rf "$web_root"/releases/.incoming-*
# The release just switched to is never rotated out, whatever its name sorts like.
ls -1d "$web_root"/releases/*/ | { grep -vxF "$target/" || true; } | sort -r | tail -n +"$keep" | xargs -r rm -rf
echo "Frontend release $release is live; kept: $(ls -1 "$web_root/releases" | tr '\n' ' ')"
# The nginx copies of the route allowlist and the static headers are installed by hand (they need root);
# a route added to deploy/nginx/routes.mjs is a 404 on the site until its allowlist is refreshed and nginx
# is reloaded.
for name in api-allowlist static-headers; do
  installed="/etc/nginx/yclients-$name.conf"
  shipped="$project_dir/deploy/nginx/$name.conf"
  if [ -f "$installed" ] && [ -f "$shipped" ] && ! cmp -s "$installed" "$shipped"; then
    echo "::warning::$installed differs from $shipped: install it and reload nginx (RUNBOOK-vm-frontend)."
  fi
done
