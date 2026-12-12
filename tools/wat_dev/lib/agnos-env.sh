# Sourced by tools/wat_dev/bin/sp-* on 7.0 branches. Points ./build at a sysroot and cache
# kept per AGNOS system image, so a 7.0 clone never touches the 6.x clones' shared ones.
#
# The wat_dev container (Dom-wat, 6.x) sets COMMA_SYSROOT_DIR, COMMA_HOST_SYSROOT_DIR and
# COMMA_HOST_CACHE_DIR to $DEV_ROOT/sysroot and $DEV_ROOT/build_cache for 6.x's AGNOS. Here they
# are overridden to:
#   $DEV_ROOT/sysroot-<hash12>      sysroot for the manifest's system image
#   $DEV_ROOT/build_cache-<hash12>  its download cache (agnos/), scons and uv caches, build markers
# keyed by the first 12 characters of the "system" hash in openpilot/system/hardware/tici/agnos.json.
# The cache is per AGNOS too: the extractor reuses cache/agnos/agnos_system.img whatever the
# manifest says.
#
# Sets: WAT_ROOT, WAT_AGNOS_MANIFEST, WAT_AGNOS_HASH, WAT_AGNOS_VERSION, WAT_AGNOS_STAMP and
# exports COMMA_SYSROOT_DIR, COMMA_HOST_SYSROOT_DIR, COMMA_HOST_CACHE_DIR, COMMA_ALLOW_EXTERNAL_BUILD_PATHS.

WAT_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "wat: run from inside a StarPilot clone" >&2; exit 1; }
WAT_AGNOS_MANIFEST="$WAT_ROOT/openpilot/system/hardware/tici/agnos.json"
[ -f "$WAT_AGNOS_MANIFEST" ] || { echo "wat: $WAT_AGNOS_MANIFEST not found (not a 7.0 tree?)" >&2; exit 1; }
: "${DEV_ROOT:?DEV_ROOT not set (run inside the wat_dev container)}"

WAT_AGNOS_HASH="$(jq -r '.[] | select(.name == "system") | .hash' "$WAT_AGNOS_MANIFEST")"
[ -n "$WAT_AGNOS_HASH" ] && [ "$WAT_AGNOS_HASH" != null ] || { echo "wat: no system hash in $WAT_AGNOS_MANIFEST" >&2; exit 1; }
WAT_AGNOS_VERSION="$(jq -r '.[] | select(.name == "system") | .url' "$WAT_AGNOS_MANIFEST" | sed -n 's|.*/agnos/\([0-9.]*\)/.*|\1|p')"

export COMMA_SYSROOT_DIR="$DEV_ROOT/sysroot-${WAT_AGNOS_HASH:0:12}"
export COMMA_HOST_SYSROOT_DIR="$COMMA_SYSROOT_DIR"
export COMMA_HOST_CACHE_DIR="$DEV_ROOT/build_cache-${WAT_AGNOS_HASH:0:12}"
# Our patch to scripts/laptop_device_build.sh: upstream only accepts these inside the checkout.
export COMMA_ALLOW_EXTERNAL_BUILD_PATHS=1
WAT_AGNOS_STAMP="$COMMA_SYSROOT_DIR/.agnos_hash"

# Belt and braces: never hand ./build the 6.x shared folders ($DEV_ROOT/sysroot, $DEV_ROOT/build_cache).
# Compared against those fixed paths, not the inherited env, so sourcing twice (sp-build -> sp-agnos-check) is fine.
if [ "$(realpath -m "$COMMA_SYSROOT_DIR")" = "$(realpath -m "$DEV_ROOT/sysroot")" ] ||
   [ "$(realpath -m "$COMMA_HOST_CACHE_DIR")" = "$(realpath -m "$DEV_ROOT/build_cache")" ]; then
  echo "wat: per-AGNOS folders resolve to the shared 6.x ones; refusing" >&2
  exit 1
fi
