#!/usr/bin/env bash
# Linux 原生运行时自举：不依赖预装 Python。
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
run_root="${ARK_RUNTIME_ROOT:-$HOME/workspace/runtime}"
lock=""
requirements=""
offline=0
force=0
check=0

fail() {
  echo "$1" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) check=1 ;;
    --offline) offline=1 ;;
    --force) force=1 ;;
    --lock) shift; lock="${1:-}" ;;
    --runtime-root) shift; run_root="${1:-}" ;;
    --requirements) shift; requirements="${1:-}" ;;
    --timeout) shift ;;
    *) fail "未知参数：$1" ;;
  esac
  shift
done

if [[ "$check" == 1 ]]; then
  exec bash "$here/ark-python.sh" --check
fi
if [[ -z "$lock" ]]; then
  candidate="$root/runtime.lock.json"
  [[ -f "$candidate" ]] || fail '找不到 runtime.lock.json'
  lock="$candidate"
fi

manifest="$(mktemp)"
block=""
req_block=""
tmp=""
cleanup() {
  status=$?
  rm -f -- "$manifest"
  [[ -n "$block" ]] && rm -f -- "$block"
  [[ -n "$req_block" ]] && rm -f -- "$req_block"
  [[ -n "$tmp" ]] && rm -rf -- "$tmp"
  return "$status"
}
trap cleanup EXIT

case "$lock" in
  http://*|https://*)
    curl -fsSL --max-time 120 "$lock" -o "$manifest" || fail '下载运行时清单失败'
    ;;
  *)
    cp -- "$lock" "$manifest"
    ;;
esac

grep -Eq '"schema"[[:space:]]*:[[:space:]]*"ark\.runtime\.lock\.v1"' "$manifest" \
  || fail '运行时清单 schema 不正确'

json_string() {
  awk -v key="\"$1\"" '
    {
      pos = index($0, key)
      if (!pos) next
      rest = substr($0, pos + length(key))
      if (rest !~ /^[[:space:]]*:[[:space:]]*"/) next
      sub(/^[[:space:]]*:[[:space:]]*"/, "", rest)
      sub(/".*$/, "", rest)
      print rest
      exit
    }
  ' "$2"
}

json_number() {
  awk -v key="\"$1\"" '
    {
      pos = index($0, key)
      if (!pos) next
      rest = substr($0, pos + length(key))
      if (rest !~ /^[[:space:]]*:[[:space:]]*[0-9]/) next
      sub(/^[[:space:]]*:[[:space:]]*/, "", rest)
      sub(/[^0-9].*$/, "", rest)
      print rest
      exit
    }
  ' "$2"
}

json_object_block() {
  awk -v key="\"$1\"" '
    {
      if (!started) {
        pos = index($0, key)
        if (!pos) next
        rest = substr($0, pos + length(key))
        if (rest !~ /^[[:space:]]*:[[:space:]]*\{/) next
        started = 1
      }
      print
      line = $0
      opens = gsub(/\{/, "", line)
      line = $0
      closes = gsub(/\}/, "", line)
      depth += opens - closes
      if (depth <= 0 && seen) exit
      seen = 1
    }
  ' "$2"
}

machine="$(uname -m)"
case "$machine" in
  x86_64|amd64) platform='linux-x86_64' ;;
  aarch64|arm64) platform='linux-aarch64' ;;
  *) fail "不支持的 Linux 架构：$machine" ;;
esac

block="$(mktemp)"
json_object_block "$platform" "$manifest" > "$block"
[[ -s "$block" ]] || fail "没有平台运行时：$platform"

python_version="$(json_string python_version "$block")"
uri="$(json_string uri "$block")"
sha="$(json_string sha256 "$block")"
bytes="$(json_number bytes "$block")"
archive_root="$(json_string archive_root "$block")"
python_rel="$(json_string python_rel "$block")"
run_version="$(json_string runtime_version "$manifest")"

[[ -n "$uri" && -n "$sha" ]] || fail "平台运行时产物未就绪：$platform"
[[ -n "$python_version" ]] || fail "平台运行时缺少 python_version：$platform"
[[ -n "$run_version" ]] || run_version="${python_version}-${sha:0:12}"

req_block="$(mktemp)"
json_object_block 'requirements' "$manifest" > "$req_block"
req_path="$(json_string path "$req_block")"
req_sha="$(json_string sha256 "$req_block")"
if [[ -z "$requirements" ]]; then
  case "$req_path" in
    /*) requirements="$req_path" ;;
    '') requirements="$root/requirements/runtime.lock" ;;
    *) requirements="$root/$req_path" ;;
  esac
fi
[[ -f "$requirements" ]] || fail "依赖锁不存在：$requirements"
actual_req_sha="$(sha256sum "$requirements" | awk '{print $1}')"
[[ -z "$req_sha" || "$actual_req_sha" == "$req_sha" ]] \
  || fail '依赖锁 SHA-256 不匹配'

cache="$run_root/cache/runtime"
mkdir -p -- "$cache"
artifact_name="$(basename "${uri%%\?*}")"
case "$artifact_name" in
  *.tar.gz) archive="$cache/${artifact_name%.tar.gz}-${sha:0:12}.tar.gz" ;;
  *.*) archive="$cache/${artifact_name%.*}-${sha:0:12}.${artifact_name##*.}" ;;
  *) archive="$cache/${artifact_name}-${sha:0:12}" ;;
esac

if [[ ! -f "$archive" || "$(sha256sum "$archive" | awk '{print $1}')" != "$sha" ]]; then
  if [[ "$offline" == 1 ]]; then
    fail "离线模式缺少运行时缓存：$archive"
  fi
  curl -fL --max-time 300 "$uri" -o "$archive" || fail '下载运行时失败'
fi

if [[ -n "$bytes" && "$(wc -c < "$archive" | tr -d ' ')" != "$bytes" ]]; then
  fail '运行时字节数不匹配'
fi
[[ "$(sha256sum "$archive" | awk '{print $1}')" == "$sha" ]] \
  || fail '运行时 SHA-256 不匹配'

python_series="$(printf '%s' "$python_version" | cut -d. -f1-2)"
[[ -n "$python_series" ]] || fail '无法从 python_version 推导 Python 系列'
python_root="$run_root/python/$python_series/$run_version"

layout_marker="$python_root/.ark-runtime-layout.json"
layout_valid=0
if [[ -d "$python_root" && -f "$layout_marker" ]]; then
  if grep -Eq '"schema"[[:space:]]*:[[:space:]]*"ark\.runtime\.layout\.v1"' "$layout_marker" \
    && grep -Fq "\"runtime_version\": \"$run_version\"" "$layout_marker" \
    && grep -Fq "\"artifact_sha256\": \"$sha\"" "$layout_marker"; then
    layout_valid=1
    if grep -Eq '"wheelhouse"[[:space:]]*:[[:space:]]*true' "$layout_marker" \
      && [[ ! -d "$python_root/wheelhouse" ]]; then
      layout_valid=0
    fi
  fi
fi

if [[ "$force" == 1 || "$layout_valid" != 1 ]]; then
  rm -rf -- "$python_root"
  tmp="$(mktemp -d "$cache/.extract-XXXXXX")"
  tar -tzf "$archive" > "$cache/.tar-list-$$" || fail '读取 tar 目录失败'
  if grep -Eq '(^/|(^|/)\.\.(/|$))' "$cache/.tar-list-$$"; then
    rm -f -- "$cache/.tar-list-$$"
    fail 'tar 包含不安全路径'
  fi
  rm -f -- "$cache/.tar-list-$$"
  if tar -tvzf "$archive" | awk 'substr($1,1,1) ~ /[hbc]/ {found=1} END {exit found ? 0 : 1}'; then
    fail 'tar 包含硬链接或设备文件'
  fi
  tar -xzf "$archive" -C "$tmp" --no-same-owner --no-same-permissions \
    || fail '解压运行时失败'

  while IFS= read -r -d '' link; do
    target="$(readlink -- "$link")" || fail "无法读取软链接：$link"
    case "$target" in
      /*) fail "tar 软链接使用绝对路径：$link -> $target" ;;
    esac
    resolved="$(realpath -m -- "$(dirname "$link")/$target" 2>/dev/null)" \
      || fail "无法解析软链接：$link -> $target"
    case "$resolved" in
      "$tmp"/*) ;;
      *) fail "tar 软链接越界：$link -> $target" ;;
    esac
  done < <(find "$tmp" -type l -print0)

  while IFS= read -r -d '' special; do
    fail "tar 包含不支持的成员类型：$special"
  done < <(find "$tmp" ! -type f ! -type d ! -type l -print0)

  source="$tmp"
  if [[ -n "$archive_root" ]]; then
    source="$tmp/$archive_root"
  fi
  [[ -d "$source" ]] || fail "运行时包缺少 archive_root：$archive_root"
  mkdir -p -- "$(dirname "$python_root")"
  rm -rf -- "$python_root"
  mv -- "$source" "$python_root"
  if [[ "$source" == "$tmp" ]]; then
    tmp=""
  fi
  wheelhouse_flag=false
  if [[ -d "$python_root/wheelhouse" ]]; then
    wheelhouse_flag=true
  fi
  cat > "$python_root/.ark-runtime-layout.json" <<EOF
{
  "schema": "ark.runtime.layout.v1",
  "runtime_version": "$run_version",
  "artifact_sha256": "$sha",
  "wheelhouse": $wheelhouse_flag
}
EOF
fi

python="$python_root/${python_rel:-bin/python3}"
if [[ ! -x "$python" ]]; then
  python="$(find "$python_root" -type f -name python3 -perm -u+x | head -n 1)"
fi
[[ -x "$python" ]] || fail '运行时包内找不到可执行 python3'

venv="$run_root/venvs/noahsark"
venv_python="$venv/bin/python"
need_venv=0
if [[ ! -x "$venv_python" || "$force" == 1 ]]; then
  need_venv=1
else
  venv_series="$("$venv_python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  [[ "$venv_series" == "$python_series" ]] || need_venv=1
fi
if [[ "$need_venv" == 1 ]]; then
  [[ -d "$venv" ]] && rm -rf -- "$venv"
  "$python" -m venv "$venv" || fail '创建 venv 失败；产物必须包含 venv/ensurepip'
fi
[[ -x "$venv_python" ]] || fail 'venv Python 不存在'

pip_args=(-m pip install --disable-pip-version-check -r "$requirements")
if [[ -d "$python_root/wheelhouse" ]]; then
  pip_args+=(--find-links "$python_root/wheelhouse" --no-index)
elif [[ "$offline" == 1 ]]; then
  pip_args+=(--no-index)
fi
PIP_DISABLE_PIP_VERSION_CHECK=1 "$venv_python" "${pip_args[@]}" \
  || fail '安装依赖失败'

mkdir -p -- "$run_root"
lock_sha="$(sha256sum "$lock" 2>/dev/null | awk '{print $1}')"
if [[ -z "$lock_sha" ]]; then
  lock_sha="$(sha256sum "$manifest" | awk '{print $1}')"
fi
now="$(date '+%Y-%m-%d %H:%M:%S')"
target="$run_root/current.json.tmp-$$"
{
  printf '{\n'
  printf '  "schema": "ark.runtime.current.v1",\n'
  printf '  "runtime_version": "%s",\n' "$run_version"
  printf '  "python_version": "%s",\n' "$python_version"
  printf '  "platform": "%s",\n' "$platform"
  printf '  "arch": "%s",\n' "$machine"
  printf '  "python_exe": "%s",\n' "$python"
  printf '  "venv": "%s",\n' "$venv"
  printf '  "venv_python": "%s",\n' "$venv_python"
  printf '  "source": "portable",\n'
  printf '  "artifact_sha256": "%s",\n' "$sha"
  printf '  "artifact_bytes": %s,\n' "${bytes:-0}"
  printf '  "lock_sha256": "%s",\n' "$lock_sha"
  printf '  "requirements_sha256": "%s",\n' "$actual_req_sha"
  printf '  "installed_at": "%s",\n' "$now"
  printf '  "switched_at": "%s",\n' "$now"
  printf '  "history": []\n'
  printf '}\n'
} > "$target"
mv -f -- "$target" "$run_root/current.json"
bash "$here/ark-python.sh" --check
