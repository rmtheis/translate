#!/usr/bin/env bash
# Cross-compile Apertium's C++ toolchain for Android arm64-v8a.
# Outputs go into $PREFIX which we bundle into the app under jniLibs/arm64-v8a/.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# -----------------------------------------------------------------------------
# Toolchain
# -----------------------------------------------------------------------------
: "${NDK:=/Users/theis/Library/Android/sdk/ndk/28.2.13676358}"
: "${ANDROID_API:=21}"
: "${ABI:=arm64-v8a}"

case "$ABI" in
  arm64-v8a)   TRIPLE=aarch64-linux-android ;;
  armeabi-v7a) TRIPLE=armv7a-linux-androideabi ;;
  *) echo "unknown ABI: $ABI"; exit 1 ;;
esac

case "$(uname -s)" in
  Darwin) HOST_OS=darwin-x86_64 ;;
  Linux)  HOST_OS=linux-x86_64 ;;
  *) echo "unknown host OS: $(uname -s)"; exit 1 ;;
esac
TOOLCHAIN="$NDK/toolchains/llvm/prebuilt/$HOST_OS"
SYSROOT="$TOOLCHAIN/sysroot"
PREFIX="$SCRIPT_DIR/out/$ABI"
BUILD="$SCRIPT_DIR/build/$ABI"
mkdir -p "$PREFIX" "$BUILD"

export CC="$TOOLCHAIN/bin/${TRIPLE}${ANDROID_API}-clang"
export CXX="$TOOLCHAIN/bin/${TRIPLE}${ANDROID_API}-clang++"
export AR="$TOOLCHAIN/bin/llvm-ar"
export RANLIB="$TOOLCHAIN/bin/llvm-ranlib"
export STRIP="$TOOLCHAIN/bin/llvm-strip"
export CFLAGS="-fPIC -O2"
export CXXFLAGS="-fPIC -O2 -std=c++17"
export LDFLAGS="-Wl,--build-id=sha1 -Wl,--hash-style=gnu"
export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig"
export PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
# pkg-config must not see host's /usr paths
export PKG_CONFIG_SYSROOT_DIR=""

CMAKE="$NDK/../../cmake/3.22.1/bin/cmake"
NINJA="$NDK/../../cmake/3.22.1/bin/ninja"
CMAKE_COMMON=(
  -DCMAKE_TOOLCHAIN_FILE="$NDK/build/cmake/android.toolchain.cmake"
  -DANDROID_ABI="$ABI"
  -DANDROID_PLATFORM="android-$ANDROID_API"
  -DCMAKE_INSTALL_PREFIX="$PREFIX"
  -DCMAKE_PREFIX_PATH="$PREFIX"
  -DCMAKE_FIND_ROOT_PATH="$PREFIX"
  -DCMAKE_MAKE_PROGRAM="$NINJA"
  -DBUILD_SHARED_LIBS=ON
  -GNinja
)

banner() { echo; echo "========== $* =========="; }

# unpack_pinned <name> <dir> [member]: unpack a library of third_party/pinned.tsv
# (a fixed version, sha256-checked) into <dir>, without its top directory.
unpack_pinned() {
  local tarball
  tarball="$("$SCRIPT_DIR/../../third_party/fetch.sh" "$1")"
  rm -rf "$2.unpacking"
  mkdir -p "$2.unpacking"
  tar -xf "$tarball" -C "$2.unpacking" --strip-components=1 ${3:+"$3"}
  mkdir -p "$(dirname "$2")"
  rm -rf "$2"
  mv "$2.unpacking" "$2"
}

# clone_head <dir> <url>: clone an upstream at its current HEAD unless <dir> is
# already there, and log the commit. scripts/source_archive.py records the commits
# after the build; the released source archives have these directories filled in.
clone_head() {
  [ -d "$1" ] || git clone --depth 1 "$2" "$1"
  if [ -d "$1/.git" ]; then
    echo "SOURCE $2 $(git -C "$1" rev-parse HEAD)"
  fi
}

# Cross-platform CPU count, capped so low-memory CI runners don't OOM linking ICU/boost/OpenFST.
: "${JOBS:=$( (nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 2) )}"
JOBS="${MAX_JOBS:-$JOBS}"

# -----------------------------------------------------------------------------
# Deps
# -----------------------------------------------------------------------------

build_utfcpp() {
  banner "utfcpp (header-only)"
  local src="$SCRIPT_DIR/deps/utfcpp"
  clone_head "$src" https://github.com/nemtrif/utfcpp.git
  mkdir -p "$BUILD/utfcpp"
  "$CMAKE" -S "$src" -B "$BUILD/utfcpp" "${CMAKE_COMMON[@]}" \
    -DUTF8_TESTS=OFF -DUTF8_SAMPLES=OFF
  "$NINJA" -C "$BUILD/utfcpp" install
}

build_pcre2() {
  banner "pcre2"
  local src="$SCRIPT_DIR/deps/pcre2"
  if [ ! -d "$src" ]; then
    unpack_pinned pcre2 "$src"
  fi
  mkdir -p "$BUILD/pcre2"
  "$CMAKE" -S "$src" -B "$BUILD/pcre2" "${CMAKE_COMMON[@]}" \
    -DPCRE2_BUILD_PCRE2_8=ON -DPCRE2_BUILD_PCRE2_16=OFF -DPCRE2_BUILD_PCRE2_32=OFF \
    -DPCRE2_BUILD_TESTS=OFF -DPCRE2_BUILD_PCRE2GREP=OFF
  "$NINJA" -C "$BUILD/pcre2" install
}

build_libxml2() {
  banner "libxml2"
  local src="$SCRIPT_DIR/deps/libxml2"
  if [ ! -d "$src" ]; then
    unpack_pinned libxml2 "$src"
  fi
  mkdir -p "$BUILD/libxml2"
  "$CMAKE" -S "$src" -B "$BUILD/libxml2" "${CMAKE_COMMON[@]}" \
    -DLIBXML2_WITH_ICONV=OFF -DLIBXML2_WITH_LZMA=OFF -DLIBXML2_WITH_PYTHON=OFF \
    -DLIBXML2_WITH_ZLIB=OFF -DLIBXML2_WITH_TESTS=OFF -DLIBXML2_WITH_PROGRAMS=OFF
  "$NINJA" -C "$BUILD/libxml2" install
}

build_icu() {
  banner "icu"
  local src="$SCRIPT_DIR/deps/icu"
  if [ ! -d "$src/source" ]; then
    unpack_pinned icu "$src"
  fi

  # Stage 1 — host build to get pkgdata / genrb / genbrk codegen tools. The cross
  # stage (--with-cross-build) reuses the host build dir, so this must match the
  # runner's platform (MacOSX on darwin, Linux on linux). Build and install dirs
  # MUST be separate; ICU's install breaks if prefix overlaps build.
  case "$(uname -s)" in
    Darwin) ICU_HOST_PLATFORM=MacOSX ;;
    Linux)  ICU_HOST_PLATFORM=Linux ;;
  esac
  local host_build="$SCRIPT_DIR/build/icu-host-build"
  local host_install="$SCRIPT_DIR/build/icu-host-install"
  if [ ! -x "$host_install/bin/icupkg" ]; then
    banner "icu — host stage ($ICU_HOST_PLATFORM)"
    rm -rf "$host_build" "$host_install"
    mkdir -p "$host_build" "$host_install"
    pushd "$host_build" >/dev/null
    env -i PATH=/usr/bin:/bin HOME="$HOME" \
      "$src/source/runConfigureICU" "$ICU_HOST_PLATFORM" --prefix="$host_install" \
      --disable-samples --disable-tests --disable-extras
    env -i PATH=/usr/bin:/bin HOME="$HOME" make -j"$JOBS"
    env -i PATH=/usr/bin:/bin HOME="$HOME" make install
    popd >/dev/null
  fi

  # Stage 2 — cross-compile for Android. --with-cross-build wants the host BUILD dir.
  banner "icu — cross stage ($ABI)"
  local cross_build="$BUILD/icu"
  rm -rf "$cross_build"
  mkdir -p "$cross_build"
  pushd "$cross_build" >/dev/null
  "$src/source/configure" \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --with-cross-build="$host_build" \
    --enable-static --enable-shared \
    --disable-samples --disable-tests --disable-extras --disable-layoutex \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CFLAGS="$CFLAGS" CXXFLAGS="$CXXFLAGS" LDFLAGS="$LDFLAGS"
  make -j"$JOBS" install
  popd >/dev/null
}

build_lttoolbox() {
  banner "lttoolbox"
  local src="$SCRIPT_DIR/lttoolbox"
  clone_head "$src" https://github.com/apertium/lttoolbox.git
  # lttoolbox >= v3.8.3 (apertium/lttoolbox@3e5dbff, 2026-05-07) hard-requires
  # Boost headers: find_package(Boost 1.58 REQUIRED) for <boost/endian/conversion.hpp>.
  # It's header-only, so vendor just the boost/ tree and hand cmake an explicit
  # Boost_INCLUDE_DIR. The NDK toolchain file pins find_package to
  # CMAKE_FIND_ROOT_PATH=$PREFIX, so a system libboost-dev would never be found —
  # same reason build_cg3 passes its own Boost_INCLUDE_DIR.
  local boost_inc="$SCRIPT_DIR/deps/boost"
  if [ ! -f "$boost_inc/boost/version.hpp" ]; then
    banner "boost 1.86.0 (headers only, for lttoolbox)"
    unpack_pinned boost-1.86.0 "$boost_inc" boost_1_86_0/boost
  fi
  mkdir -p "$BUILD/lttoolbox"
  "$CMAKE" -S "$src" -B "$BUILD/lttoolbox" "${CMAKE_COMMON[@]}" \
    -DBUILD_TESTING=OFF \
    -DBoost_NO_SYSTEM_PATHS=ON \
    -DBoost_INCLUDE_DIR="$boost_inc"
  "$NINJA" -C "$BUILD/lttoolbox" install
}

build_apertium() {
  banner "apertium (autotools)"
  local src="$SCRIPT_DIR/apertium"
  clone_head "$src" https://github.com/apertium/apertium.git
  if [ ! -f "$src/configure" ]; then
    pushd "$src" >/dev/null
    autoreconf -fi
    popd >/dev/null
  fi
  # Apertium's Makefile.am only adds -I$(top_srcdir) to AM_CPPFLAGS, not $(top_builddir),
  # so out-of-tree builds can't find the generated apertium/apertium_config.h. Build in-tree.
  pushd "$src" >/dev/null
  make distclean 2>/dev/null || true
  ./configure \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --disable-docs \
    --disable-shared --enable-static \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CPPFLAGS="-I$PREFIX/include -I$PREFIX/include/libxml2 -I$PREFIX/include/utf8cpp -I$SCRIPT_DIR/deps/boost" \
    LDFLAGS="-L$PREFIX/lib $LDFLAGS" \
    PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
  make -j"$JOBS"
  make install
  popd >/dev/null
}

build_lex_tools() {
  banner "apertium-lex-tools (lrx-proc, lsx-proc)"
  local src="$SCRIPT_DIR/apertium-lex-tools"
  clone_head "$src" https://github.com/apertium/apertium-lex-tools.git
  if [ ! -f "$src/configure" ]; then
    pushd "$src" >/dev/null
    autoreconf -fi
    popd >/dev/null
  fi
  pushd "$src" >/dev/null
  make distclean 2>/dev/null || true
  ./configure \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --disable-shared --enable-static \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CPPFLAGS="-I$PREFIX/include -I$PREFIX/include/libxml2 -I$PREFIX/include/utf8cpp -I$SCRIPT_DIR/deps/boost" \
    LDFLAGS="-L$PREFIX/lib $LDFLAGS" \
    PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
  make -j"$JOBS"
  make install
  popd >/dev/null
}

build_recursive() {
  banner "apertium-recursive (rtx-proc)"
  local src="$SCRIPT_DIR/apertium-recursive"
  clone_head "$src" https://github.com/apertium/apertium-recursive.git
  if [ ! -f "$src/configure" ]; then
    pushd "$src" >/dev/null
    autoreconf -fi
    popd >/dev/null
  fi
  pushd "$src" >/dev/null
  make distclean 2>/dev/null || true
  ./configure \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --disable-shared --enable-static \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CPPFLAGS="-I$PREFIX/include -I$PREFIX/include/libxml2 -I$PREFIX/include/utf8cpp -I$SCRIPT_DIR/deps/boost" \
    LDFLAGS="-L$PREFIX/lib $LDFLAGS" \
    PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
  make -j"$JOBS"
  make install
  popd >/dev/null
}

build_anaphora() {
  banner "apertium-anaphora"
  local src="$SCRIPT_DIR/apertium-anaphora"
  clone_head "$src" https://github.com/apertium/apertium-anaphora.git
  if [ ! -f "$src/configure" ]; then
    pushd "$src" >/dev/null
    autoreconf -fi
    popd >/dev/null
  fi
  pushd "$src" >/dev/null
  make distclean 2>/dev/null || true
  ./configure \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --disable-shared --enable-static \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CPPFLAGS="-I$PREFIX/include -I$PREFIX/include/libxml2 -I$PREFIX/include/utf8cpp -I$SCRIPT_DIR/deps/boost" \
    LDFLAGS="-L$PREFIX/lib $LDFLAGS" \
    PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
  make -j"$JOBS"
  make install
  popd >/dev/null
}

build_separable() {
  banner "apertium-separable (lsx-proc)"
  local src="$SCRIPT_DIR/apertium-separable"
  clone_head "$src" https://github.com/apertium/apertium-separable.git
  if [ ! -f "$src/configure" ]; then
    pushd "$src" >/dev/null
    autoreconf -fi
    popd >/dev/null
  fi
  pushd "$src" >/dev/null
  make distclean 2>/dev/null || true
  ./configure \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --disable-shared --enable-static \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CPPFLAGS="-I$PREFIX/include -I$PREFIX/include/libxml2 -I$PREFIX/include/utf8cpp -I$SCRIPT_DIR/deps/boost" \
    LDFLAGS="-L$PREFIX/lib $LDFLAGS" \
    PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig"
  make -j"$JOBS"
  make install
  popd >/dev/null
}

build_rapidjson() {
  banner "rapidjson (header-only, for cg3)"
  local src="$SCRIPT_DIR/deps/rapidjson"
  clone_head "$src" https://github.com/Tencent/rapidjson.git
  mkdir -p "$BUILD/rapidjson"
  "$CMAKE" -S "$src" -B "$BUILD/rapidjson" "${CMAKE_COMMON[@]}" \
    -DRAPIDJSON_BUILD_DOC=OFF -DRAPIDJSON_BUILD_EXAMPLES=OFF \
    -DRAPIDJSON_BUILD_TESTS=OFF -DRAPIDJSON_BUILD_THIRDPARTY_GTEST=OFF
  "$NINJA" -C "$BUILD/rapidjson" install
}

build_openfst() {
  banner "openfst (HFST backend)"
  local src="$SCRIPT_DIR/openfst"
  if [ ! -d "$src" ]; then
    unpack_pinned openfst "$src"
    # Patch configure.ac: the float-equality check uses AC_RUN_IFELSE which aborts
    # under cross-compile because it can't execute target binaries. Supply a
    # cross-compile fallback that assumes the check passes on arm64.
    python3 - "$src/configure.ac" <<'PY'
import sys
p = sys.argv[1]
with open(p) as f: c = f.read()
if 'Compile with -msse' in c and 'Cross-compiling; assuming float equality' not in c:
    needle = 'Compile with -msse -mfpmath=sse if using g++."\n              ]))])'
    repl   = ('Compile with -msse -mfpmath=sse if using g++."\n              ]))],\n'
              '              [echo "Cross-compiling; assuming float equality is good on target"])')
    c = c.replace(needle, repl, 1)
    open(p,'w').write(c)
PY
    (cd "$src" && autoreconf -fi)
  fi
  pushd "$src" >/dev/null
  make distclean 2>/dev/null || true
  ./configure \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --disable-shared --enable-static \
    --disable-bin \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CPPFLAGS="-I$PREFIX/include" \
    LDFLAGS="-L$PREFIX/lib $LDFLAGS"
  make -j"$JOBS"
  make install
  popd >/dev/null
}

build_hfst() {
  banner "hfst"
  local src="$SCRIPT_DIR/hfst"
  clone_head "$src" https://github.com/hfst/hfst.git
  [ -f "$PREFIX/include/fst/fst.h" ] || build_openfst
  # HFST's HfstInputStream.h has the Tropical/Log forward-declaration guards
  # swapped: TropicalWeightInputStream is declared only under HAVE_OPENFST_LOG,
  # but used under HAVE_OPENFST alone — so --without-openfst-log builds fail
  # to find the type. Swap the two class names. Idempotent.
  python3 - "$src/libhfst/src/HfstInputStream.h" <<'PY'
import sys
p = sys.argv[1]
with open(p) as f: c = f.read()
bad = ('#if HAVE_OPENFST\n    class LogWeightInputStream;\n'
       '#if HAVE_OPENFST_LOG || HAVE_LEAN_OPENFST_LOG\n'
       '    class TropicalWeightInputStream;\n#endif\n#endif')
good = ('#if HAVE_OPENFST\n    class TropicalWeightInputStream;\n'
        '#if HAVE_OPENFST_LOG || HAVE_LEAN_OPENFST_LOG\n'
        '    class LogWeightInputStream;\n#endif\n#endif')
if bad in c:
    open(p,'w').write(c.replace(bad, good, 1))
PY
  # HFST's .yy files use bison 3.x syntax. macOS ships bison 2.3 in /usr/bin.
  # Prefer Homebrew's bison if present; fall back to whatever's in PATH (Linux CI).
  local bison_path=""
  for d in /usr/local/opt/bison/bin /opt/homebrew/opt/bison/bin; do
    [ -x "$d/bison" ] && bison_path="$d"
  done
  if [ -n "$bison_path" ]; then
    export PATH="$bison_path:$PATH"
  fi
  if [ ! -f "$src/configure" ]; then
    pushd "$src" >/dev/null
    autoreconf -fi
    popd >/dev/null
  fi
  pushd "$src" >/dev/null
  make distclean 2>/dev/null || true
  # AX_CHECK_ICU prefers `icu-config` over pkg-config, and pkg-config's output
  # for icu-i18n doesn't include the transitive `icu-uc` dep (it's marked
  # Requires.private). Use the icu-config we installed with ICU — it returns
  # all three libs (`-licui18n -licuuc -licudata`).
  ./configure \
    --host="$TRIPLE" \
    --prefix="$PREFIX" \
    --disable-shared --enable-static \
    --without-sfst --with-openfst --without-openfst-log \
    --without-foma --without-xfsm --without-readline \
    --enable-proc \
    CC="$CC" CXX="$CXX" AR="$AR" RANLIB="$RANLIB" \
    CPPFLAGS="-I$PREFIX/include -I$SCRIPT_DIR/shims" \
    LDFLAGS="-L$PREFIX/lib $LDFLAGS" \
    PKG_CONFIG_LIBDIR="$PREFIX/lib/pkgconfig" \
    ICU_CONFIG="$PREFIX/bin/icu-config"
  make -j"$JOBS"
  make install
  popd >/dev/null
}

build_cg3() {
  banner "cg3 (GPLv3)"
  local src="$SCRIPT_DIR/cg3"
  clone_head "$src" https://github.com/GrammarSoft/cg3.git
  [ -f "$PREFIX/include/rapidjson/rapidjson.h" ] || build_rapidjson
  # cg3 doesn't vendor boost; its get-boost.sh would fetch 1.65.1 into
  # include/boost/ with no check. Same version here, from the pinned tarball.
  if [ ! -f "$src/include/boost/version.hpp" ]; then
    banner "cg3 — Boost 1.65.1"
    unpack_pinned boost-1.65.1 "$src/include/boost-pkg" boost_1_65_1/boost
    rm -rf "$src/include/boost"
    mv "$src/include/boost-pkg/boost" "$src/include/"
    rm -rf "$src/include/boost-pkg"
  fi
  mkdir -p "$BUILD/cg3"
  "$CMAKE" -S "$src" -B "$BUILD/cg3" "${CMAKE_COMMON[@]}" \
    -DUSE_TCMALLOC=OFF -DMASTER_PROJECT=ON \
    -DENABLE_PROFILING=OFF \
    -DRapidJSON_DIR="$PREFIX/lib/cmake/RapidJSON" \
    -DBOOST_ROOT="$src/include" \
    -DBoost_NO_SYSTEM_PATHS=ON \
    -DBoost_INCLUDE_DIR="$src/include" \
    -DICU_ROOT="$PREFIX" \
    -DCMAKE_CXX_FLAGS="$CXXFLAGS -I$SCRIPT_DIR/shims" \
    -DCMAKE_C_FLAGS="$CFLAGS -I$SCRIPT_DIR/shims"
  "$NINJA" -C "$BUILD/cg3" install
}

# -----------------------------------------------------------------------------
# Orchestration
# -----------------------------------------------------------------------------

case "${1:-all}" in
  utfcpp)    build_utfcpp ;;
  pcre2)     build_pcre2 ;;
  xml2)      build_libxml2 ;;
  icu)       build_icu ;;
  lttoolbox) build_lttoolbox ;;
  apertium)  build_apertium ;;
  cg3)       build_cg3 ;;
  lex-tools) build_lex_tools ;;
  recursive) build_recursive ;;
  separable) build_separable ;;
  anaphora)  build_anaphora ;;
  hfst)      build_hfst ;;
  openfst)   build_openfst ;;
  deps)      build_utfcpp; build_pcre2; build_libxml2; build_icu ;;
  all)       build_utfcpp; build_pcre2; build_libxml2; build_icu
             build_lttoolbox; build_apertium; build_lex_tools
             build_recursive; build_separable; build_anaphora
             build_cg3; build_openfst; build_hfst ;;
  *)         echo "usage: $0 [utfcpp|pcre2|xml2|icu|lttoolbox|apertium|cg3|openfst|hfst|deps|all]"
             exit 1 ;;
esac
