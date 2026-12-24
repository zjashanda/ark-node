#!/usr/bin/env bash
# 统一运行时启动器：从 current.json 读取 venv，不静默回退系统 Python。
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
node_root="$(dirname "$here")"
runtime_root="${ARK_RUNTIME_ROOT:-$HOME/workspace/runtime}"
current="$runtime_root/current.json"

json_get() {
  local key="$1" file="$2"
  awk -v key="\"$key\"" '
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
  ' "$file"
}

if [[ ! -f "$current" ]]; then
  # runtime bootstrap must be reachable before any runtime exists (chicken-and-egg).
  if [[ "${1:-}" == "-m" && "${2:-}" == "ark_node" && "${3:-}" == "runtime" && "${4:-}" == "bootstrap" ]]; then
    PY="${ARK_NODE_PYTHON:-python3}"
    if command -v "$PY" >/dev/null 2>&1; then
      repo_parent="$(dirname "$node_root")"
      export PYTHONPATH="$node_root${PYTHONPATH:+:$PYTHONPATH}"
      if [[ -d "$repo_parent/lstest" ]]; then export PYTHONPATH="$repo_parent:$PYTHONPATH"; fi
      exec "$PY" "$@"
    fi
    printf '%s\n' '{"ok":false,"code":"BLOCKED_RUNTIME_UNAVAILABLE","detail":"no system python3 for runtime bootstrap; install Python 3.8+ or set ARK_NODE_PYTHON","platform":"linux","source":"NA-RUNTIME-NOT-READY"}'
    exit 2
  fi
  printf '%s\n' '{"ok":false,"code":"BLOCKED_RUNTIME_UNAVAILABLE","detail":"current.json 不存在","platform":"linux","source":"NA-RUNTIME-NOT-READY"}'
  exit 2
fi

python="$(json_get venv_python "$current")"
venv="$(json_get venv "$current")"
runtime_version="$(json_get runtime_version "$current")"
source="$(json_get source "$current")"
lock_sha="$(json_get lock_sha256 "$current")"

if [[ -z "$python" || ! -x "$python" ]]; then
  printf '%s\n' '{"ok":false,"code":"BLOCKED_RUNTIME_UNAVAILABLE","detail":"venv Python 不存在或不可执行","platform":"linux","source":"NA-RUNTIME-NOT-READY"}'
  exit 2
fi

repo_parent="$(dirname "$node_root")"
orig_pythonpath="${PYTHONPATH:-}"
export PYTHONPATH="$node_root"
if [[ -d "$repo_parent/lstest" ]]; then export PYTHONPATH="$repo_parent:$PYTHONPATH"; fi
if [[ -n "$orig_pythonpath" ]]; then export PYTHONPATH="$PYTHONPATH:$orig_pythonpath"; fi

if [[ ${1:-} == "--check" && $# -eq 1 ]]; then
  py_version="$($python --version 2>&1 | awk '{print $2}')"
  import_code='import ark_node'
  if [[ -d "$repo_parent/lstest" ]]; then import_code='import ark_node; import lstest.scripts'; fi
  if ! import_output="$($python -c "$import_code" 2>&1)"; then
    printf '{"ok":false,"code":"RUNTIME_VERIFY_FAILED","detail":"%s","platform":"linux","import_checks":"FAILED"}\n' "$import_output"
    exit 1
  fi
  if ! pip_output="$($python -m pip check 2>&1)"; then
    printf '{"ok":false,"code":"RUNTIME_LOCK_MISMATCH","detail":"%s","platform":"linux","import_checks":"OK"}\n' "$pip_output"
    exit 1
  fi
  printf '{"ok":true,"code":"OK","platform":"linux","arch":"%s","python":"%s","python_version":"%s","runtime_version":"%s","venv":"%s","source":"%s","lock_sha256":"%s","import_checks":"OK","pip_check":"OK"}\n' \
    "$(uname -m)" "$python" "$py_version" "$runtime_version" "$venv" "$source" "$lock_sha"
  exit 0
fi

export VIRTUAL_ENV="$venv"
export PATH="$(dirname "$python"):$PATH"
export ARK_NODE_ROOT="$node_root"
exec "$python" "$@"
