#!/usr/bin/env bash
# Build a public, self-contained application kit on Ubuntu 24.04 x86_64.
set -euo pipefail
umask 022
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -m) == x86_64 ]]
python3.12 -c 'import sys; assert sys.version_info[:2] == (3,12)'
repo=$(git rev-parse --show-toplevel)
revision=$(git -C "$repo" rev-parse HEAD)
out=$(realpath -m "${1:?Supply an empty output directory}")
mkdir -p "$out"
archive="$out/tigerbot-worker-$revision.tar.gz"
[[ ! -e $archive && ! -e $archive.sha256 ]]
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
kit="$stage/tigerbot-recovery"
mkdir -p "$kit/wheels" "$kit/runtime"
# Only commit objects and an explicit ref are distributed. Local Git
# configuration, remotes, hooks, credentials, logs and untracked files stay out.
git init --bare -q "$stage/source"
git --git-dir="$stage/source" fetch -q --depth=1 --no-tags "$repo" "$revision:refs/heads/main"
mkdir -p "$kit/source.git/refs/heads"
cp -R "$stage/source/objects" "$kit/source.git/"
cp "$stage/source/refs/heads/main" "$kit/source.git/refs/heads/main"
if [[ -f $stage/source/shallow ]]; then cp "$stage/source/shallow" "$kit/source.git/"; fi
printf 'ref: refs/heads/main\n' > "$kit/source.git/HEAD"
printf '[core]\n\tbare = true\n\trepositoryformatversion = 0\n' > "$kit/source.git/config"
git --git-dir="$kit/source.git" fsck --full
git --git-dir="$kit/source.git" show "$revision:deploy/tigerbot/recovery/restore.sh" > "$kit/restore.sh"
chmod 755 "$kit/restore.sh"
git --git-dir="$kit/source.git" show "$revision:deploy/tigerbot/recovery/README.md" > "$kit/README.md"
git --git-dir="$kit/source.git" show "$revision:requirements.txt" > "$stage/requirements.txt"
printf '%s\n' "$revision" > "$kit/REVISION"
# Match the Node 24 distribution used on the research worker, including its license.
node_version=v24.22.3
node_pkg=node-$node_version-linux-x64
curl --fail --location --silent --show-error --retry 2 --max-time 180 \
  "https://nodejs.org/dist/$node_version/$node_pkg.tar.xz" -o "$stage/node.tar.xz"
echo "4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb  $stage/node.tar.xz" | sha256sum -c -
tar -xJf "$stage/node.tar.xz" -C "$stage" "$node_pkg/bin/node" "$node_pkg/LICENSE"
install -m 0755 "$stage/$node_pkg/bin/node" "$kit/runtime/node"
install -m 0644 "$stage/$node_pkg/LICENSE" "$kit/runtime/LICENSE"
"$kit/runtime/node" --version
python3.12 -m pip wheel --disable-pip-version-check --wheel-dir "$kit/wheels" -r "$stage/requirements.txt"
(
 cd "$kit"
 find . -type f ! -name SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS
)
tar -C "$stage" -czf "$out/.tigerbot-$revision.tmp" tigerbot-recovery
mv "$out/.tigerbot-$revision.tmp" "$archive"
(cd "$out" && sha256sum "$(basename "$archive")" > "$(basename "$archive").sha256")
echo "$archive"
