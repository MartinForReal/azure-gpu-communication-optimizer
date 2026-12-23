#!/bin/sh
# Both the real builder and host dispatch rehearsal must use the same tree.
set -eu
fail() { printf '%s\n' "$1" >&2; exit 1; }
src=$1
pin=826b3e67e00e479cba37196806a5e310bf1adb20
[ "$(git -C "$src" rev-parse --show-toplevel)" = "$src" ] || fail 'Use the checkout root.'
[ "$(git -C "$src" rev-parse HEAD)" = "$pin" ] || fail 'Wrong nccl-tests revision.'
# The operator's status.showUntrackedFiles must not hide local headers.
changes=$(git -C "$src" status --porcelain --ignored --untracked-files=all)
[ -z "$changes" ] || fail 'Use a fresh nccl-tests checkout without old build products.'
printf '%s\n' "$pin"
