#!/usr/bin/env bash
# Run on a Linux build host. Pass the Hive checkout and the eth-cpp binary.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
target="${1:?Hive root}/clients/eth-cpp"
client=${2:?path to eth-cpp}
transport=${3:?path to static eth-rlpx}
test -d "$1/simulators/ethereum"
mkdir -p "$target"
stage=$(mktemp -d "$target/.stage-XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
cp "$here"/{hive.yaml,Dockerfile} "$target/"
CGO_ENABLED=0 go build -o "$stage/hive-launch" "$here/main.go"
mkdir -p "$stage/hive-bin"
ln -s ../hive-launch "$stage/hive-bin/enode.sh"
cp "$client" "$stage/eth-cpp"
cp "$transport" "$stage/eth-rlpx"
printf '%s\n' "eth-cpp/$(sha256sum "$client" | cut -c1-12)" >"$stage/version.txt"
ldd "$client" | awk '$2 == "=>" && $3 ~ /^\// {print $3} $1 ~ /^\// {print $1}' |
 while read -r lib; do cp -L --parents "$lib" "$stage/"; done
if test -e "$target/rootfs"; then
 test -f "$target/rootfs/hive-launch" || exit 1
 mv "$target/rootfs" "$stage.old"
fi
mv "$stage" "$target/rootfs"
rm -rf "$stage.old"
