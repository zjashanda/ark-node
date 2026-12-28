#!/bin/sh
# Frozen sync engine v1 (Linux).  Declarative plan only; never executes plan text.
set -eu

ENGINE_VERSION=1
SCHEMA=ark.sync.receipt.v1
EXIT_OK=0
EXIT_PARTIAL=2
EXIT_BLOCKED=3
EXIT_INVALID=4
EXIT_LOCKED=5
EXIT_DEPENDENCY=6

INSTALL=0
CHECK=0
SYNC=0
RECEIPT=0
FORCE=0
OFFLINE=0
ROOT=""
POINTER=""

while [ $# -gt 0 ]; do
  case "$1" in
    --install) INSTALL=1 ;;
    --check) CHECK=1 ;;
    --sync) SYNC=1 ;;
    --receipt) RECEIPT=1 ;;
    --force) FORCE=1 ;;
    --offline) OFFLINE=1 ;;
    --root) shift; ROOT="${1:-}" ;;
    --pointer) shift; POINTER="${1:-}" ;;
    -h|--help)
      echo "usage: $0 [--install] [--check] [--sync] [--receipt] [--force] [--offline] [--root DIR] [--pointer URL]"
      exit $EXIT_OK ;;
    *) echo "INVALID: unknown arg $1"; exit $EXIT_INVALID ;;
  esac
  shift
done

WS="${ROOT:-${ARK_WORKSPACE_ROOT:-$HOME/workspace}}"
NODE="${ARK_NODE_NAME:-$(hostname 2>/dev/null || echo unknown)}"
NODE=$(printf '%s' "$NODE" | tr 'A-Z' 'a-z')
[ -n "$NODE" ] || NODE=unknown
POINTER_URL="${POINTER:-${ARK_SYNC_POINTER:-https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/sync/latest.txt}}"
SYNC_DIR="$WS/sync"
# Record separator used below: US (0x1f), never a tab.
SEP=$(printf '\037')
RECEIPT_FILE="$WS/sync-receipt.txt"

read_json_version() {
  [ -f "$1" ] || { echo unknown; return; }
  value=$(awk -F'"' '/"runtime_version"[[:space:]]*:/ {print $4; exit}' "$1")
  [ -n "$value" ] && echo "$value" || echo unknown
}
RUNTIME_VERSION=$(read_json_version "$WS/runtime/current.json")
LOCK_PATH="$WS/runtime/runtime.lock.json"
[ -f "$LOCK_PATH" ] || LOCK_PATH="$WS/runtime.lock.json"
LOCK_RUNTIME=$(read_json_version "$LOCK_PATH")
if [ "$RUNTIME_VERSION" = "unknown" ] || [ "$LOCK_RUNTIME" = "unknown" ]; then
  RUNTIME_LOCK=unknown
elif [ "$RUNTIME_VERSION" = "$LOCK_RUNTIME" ]; then
  RUNTIME_LOCK=match
else
  RUNTIME_LOCK=mismatch
fi

mkdir -p "$WS" "$SYNC_DIR"

if [ "$RECEIPT" = "1" ]; then
  [ -f "$RECEIPT_FILE" ] && cat "$RECEIPT_FILE"
  exit $EXIT_OK
fi

need() {
  command -v "$1" >/dev/null 2>&1 || { echo "BLOCKED: missing dependency $1"; exit $EXIT_DEPENDENCY; }
}

download() {
  url="$1"; dest="$2"
  mkdir -p "$(dirname "$dest")"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 -o "$dest" "$url" < /dev/null || return 1
  else
    wget -qO "$dest" "$url" < /dev/null || return 1
  fi
}

sha256() {
  # coreutils prefixes the line with a backslash when the path contains one
  # (e.g. a Windows-style root passed from Git bash); strip it.
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}' | tr -d '\\'
  else
    shasum -a 256 "$1" | awk '{print $1}' | tr -d '\\'
  fi
}

file_bytes() { wc -c < "$1" | tr -d ' '; }

kv() {
  awk -v key="$2" -F= '$1==key {sub(/^[^=]*=/,""); sub(/\r$/,""); print; exit}' "$1"
}

verify_artifact() {
  path="$1"; want_sha="$2"; want_bytes="$3"
  [ -f "$path" ] || return 1
  if [ -n "$want_bytes" ] && [ "$(file_bytes "$path")" != "$want_bytes" ]; then
    return 1
  fi
  if [ -n "$want_sha" ] && [ "$(sha256 "$path")" != "$want_sha" ]; then
    return 1
  fi
  return 0
}

write_receipt() {
  status="$1"; plan_sha="$2"; plan_url="$3"; reason="$4"; details="${5:-}"
  tmp="$RECEIPT_FILE.tmp"
  {
    echo "schema=$SCHEMA"
    echo "engine=ark-sync-v1"
    echo "engine_version=$ENGINE_VERSION"
    echo "engine_sha256=$(sha256 "$0")"
    echo "status=$status"
    echo "node=$NODE"
    echo "checked_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "plan_sha256=$plan_sha"
    echo "plan_url=$plan_url"
    echo "reason=$reason"
    echo "runtime=$RUNTIME_VERSION"
    echo "lock=$RUNTIME_LOCK"
    echo "lock_path=$LOCK_PATH"
  } > "$tmp"
  if [ -n "$details" ] && [ -f "$details" ]; then
    cat "$details" >> "$tmp"
  fi
  mv "$tmp" "$RECEIPT_FILE"
}

# Single source of truth for "when did this node last sync".
# The legacy engine wrote repos/last_sync.json in two different shapes and then
# stopped; readers kept trusting the stale file.  v1 now owns it.
write_last_sync() {
  plan_sha="$1"; release="$2"; commits_file="$3"
  ls_file="$WS/repos/last_sync.json"
  mkdir -p "$(dirname "$ls_file")"
  tmp="$ls_file.tmp"
  {
    printf '{\n'
    printf '  "schema": "ark.workspace-sync-state.v2",\n'
    printf '  "node": "%s",\n' "$NODE"
    printf '  "release": "%s",\n' "$release"
    printf '  "plan_sha256": "%s",\n' "$plan_sha"
    printf '  "checked_at": "%s",\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf '  "repos": {'
    if [ -z "$commits_file" ] || [ ! -s "$commits_file" ]; then
      commits_file="$SYNC_DIR/.repo_commits_scan.txt"
      : > "$commits_file"
      for stamp in "$WS"/repos/*/.ark_version; do
        [ -f "$stamp" ] || continue
        repo_name=$(basename "$(dirname "$stamp")")
        repo_commit=$(awk '{print $1; exit}' "$stamp")
        [ -n "$repo_commit" ] && printf '%s|%s\n' "$repo_name" "$repo_commit" >> "$commits_file"
      done
    fi
    if [ -s "$commits_file" ]; then
      awk -F'|' 'NR>1{printf ","} {printf "\n    \"%s\": \"%s\"", $1, $2} END{if (NR) printf "\n  "}' "$commits_file"
    fi
    printf '}\n}\n'
  } > "$tmp"
  mv "$tmp" "$ls_file"
}

need tar
need awk
need tr
if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
  echo "BLOCKED: missing dependency curl/wget"
  exit $EXIT_DEPENDENCY
fi
if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
  echo "BLOCKED: missing dependency sha256sum/shasum"
  exit $EXIT_DEPENDENCY
fi

LOCK="$SYNC_DIR/.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  echo "LOCKED: another sync is running"
  exit $EXIT_LOCKED
fi
trap 'rmdir "$LOCK" 2>/dev/null || true' EXIT INT TERM

if [ "$OFFLINE" = "1" ]; then
  echo "BLOCKED: offline mode cannot verify a remote plan"
  exit $EXIT_BLOCKED
fi

POINTER_FILE="$SYNC_DIR/pointer.txt"
download "$POINTER_URL" "$POINTER_FILE" || { echo "BLOCKED: pointer download"; exit $EXIT_BLOCKED; }
[ "$(kv "$POINTER_FILE" schema)" = "ark.sync.pointer.v1" ] || { echo "INVALID: pointer schema"; exit $EXIT_INVALID; }
PLAN_URL=$(kv "$POINTER_FILE" plan_url)
PLAN_SHA=$(kv "$POINTER_FILE" plan_sha256)
PLAN_BYTES=$(kv "$POINTER_FILE" plan_bytes)
RELEASE=$(kv "$POINTER_FILE" release)
[ -n "$PLAN_URL" ] && [ -n "$PLAN_SHA" ] || { echo "INVALID: pointer missing plan"; exit $EXIT_INVALID; }

PLAN_FILE="$SYNC_DIR/plan.txt"
download "$PLAN_URL" "$PLAN_FILE" || { echo "BLOCKED: plan download"; exit $EXIT_BLOCKED; }
verify_artifact "$PLAN_FILE" "$PLAN_SHA" "$PLAN_BYTES" || { echo "INVALID: plan hash"; exit $EXIT_INVALID; }

MARKER="$SYNC_DIR/.plan_sha256"
PREV=""
[ -f "$MARKER" ] && PREV=$(tr -d '\r' < "$MARKER")
# "missing pulls now": a repo that is absent locally must be restored even when
# the plan hash has not changed.
MISSING=0
awk -v sep="$SEP" 'BEGIN{RS="";FS="\n"} { t=""; d=""; n=""; for (i=1;i<=NF;i++) { if ($i=="[repo]") t="repo"; else if ($i ~ /^dest=/) { sub(/^dest=/,"",$i); d=$i } else if ($i ~ /^nodes=/) { sub(/^nodes=/,"",$i); n=$i } } if (t=="repo" && d!="") printf "%s%s%s\n", d, sep, n }' "$PLAN_FILE" > "$SYNC_DIR/.repo_dests"
while IFS="$SEP" read -r rel scope; do
  [ -n "$rel" ] || continue
  if [ -n "$scope" ]; then
    SCOPE_LC=$(printf '%s' "$scope" | tr 'A-Z' 'a-z')
    case ",$SCOPE_LC," in
      *",$NODE,"*) ;;
      *) continue ;;
    esac
  fi
  [ -d "$WS/$rel" ] || MISSING=1
done < "$SYNC_DIR/.repo_dests"
if [ "$FORCE" != "1" ] && [ "$MISSING" = "0" ] && [ "$PREV" = "$PLAN_SHA" ]; then
  if [ "$CHECK" = "1" ]; then
    echo "UP_TO_DATE $RELEASE"
    exit $EXIT_OK
  fi
  if [ "$SYNC" = "1" ]; then
    write_receipt PASS "$PLAN_SHA" "$PLAN_URL" "up-to-date"
    write_last_sync "$PLAN_SHA" "$RELEASE" ""
    echo "PASS up-to-date"
    exit $EXIT_OK
  fi
fi

if [ "$CHECK" = "1" ]; then
  echo "UPDATE_AVAILABLE $RELEASE"
  exit $EXIT_PARTIAL
fi
if [ "$SYNC" != "1" ] && [ "$INSTALL" != "1" ]; then
  echo "INVALID: use --install, --check, --sync or --receipt"
  exit $EXIT_INVALID
fi

STAGING="$SYNC_DIR/staging"
LKG="$SYNC_DIR/.lkg"
CACHE="$SYNC_DIR/.cache"
mkdir -p "$STAGING" "$LKG" "$CACHE"
ITEMS="$SYNC_DIR/items.txt"
RESULTS="$SYNC_DIR/.items_result.txt"
: > "$RESULTS"

# Records are separated by US (0x1f), not a tab: tab is IFS whitespace and would
# collapse empty fields, silently shifting columns.

awk -v sep="$SEP" 'BEGIN{RS="";FS="\n"} {
  type=""; name=""; url=""; sha=""; bytes=""; dest=""; nodes=""; required=""; commit=""; mode="";
  for (i=1;i<=NF;i++) {
    line=$i;
    if (line ~ /^\[file\]$/) { type="file"; continue }
    if (line ~ /^\[repo\]$/) { type="repo"; continue }
    if (line ~ /^name=/) { sub(/^name=/,"",line); name=line }
    else if (line ~ /^url=/) { sub(/^url=/,"",line); url=line }
    else if (line ~ /^sha256=/) { sub(/^sha256=/,"",line); sha=line }
    else if (line ~ /^bytes=/) { sub(/^bytes=/,"",line); bytes=line }
    else if (line ~ /^dest=/) { sub(/^dest=/,"",line); dest=line }
    else if (line ~ /^nodes=/) { sub(/^nodes=/,"",line); nodes=line }
    else if (line ~ /^required=/) { sub(/^required=/,"",line); required=line }
    else if (line ~ /^commit=/) { sub(/^commit=/,"",line); commit=line }
    else if (line ~ /^mode=/) { sub(/^mode=/,"",line); mode=line }
  }
  if (type != "") { if (required=="") required="1"; printf "%s%s%s%s%s%s%s%s%s%s%s%s%s%s%s%s%s%s%s\n", type,sep,name,sep,url,sep,sha,sep,bytes,sep,dest,sep,nodes,sep,required,sep,commit,sep,mode }
}' "$PLAN_FILE" > "$ITEMS"

FAILURES=0
COUNT=0
REPO_NAMES=""
COMMITS="$SYNC_DIR/.repo_commits.txt"
: > "$COMMITS"
while IFS="$SEP" read -r TYPE NAME URL SHA BYTES DEST NODES REQUIRED COMMIT MODE || [ -n "${TYPE:-}" ]; do
  [ -n "${TYPE:-}" ] || continue
  if [ -n "$NODES" ]; then
    NODES_LC=$(printf '%s' "$NODES" | tr 'A-Z' 'a-z')
    case ",$NODES_LC," in
      *",$NODE,"*) ;;
      *) continue ;;
    esac
  fi
  COUNT=$((COUNT + 1))
  [ "$TYPE" = "repo" ] && REPO_NAMES="$REPO_NAMES $NAME"
  [ "$TYPE" = "repo" ] && [ -n "$COMMIT" ] && printf '%s|%s\n' "$NAME" "$COMMIT" >> "$COMMITS"
  FROM_CACHE=0
  TMP="$STAGING/$NAME.download"
  if [ "$TYPE" = "repo" ] && [ -n "$SHA" ] && [ -f "$CACHE/$NAME-$SHA.tar" ]; then
    if verify_artifact "$CACHE/$NAME-$SHA.tar" "$SHA" "$BYTES" >/dev/null 2>&1; then
      TMP="$CACHE/$NAME-$SHA.tar"
      FROM_CACHE=1
    else
      rm -f "$CACHE/$NAME-$SHA.tar"
    fi
  fi
  if [ "$FROM_CACHE" -eq 0 ] && ! download "$URL" "$TMP"; then
    FAILURES=$((FAILURES + 1))
    echo "$TYPE $NAME FAIL download" >> "$RESULTS"
    [ "$REQUIRED" = "1" ] && { write_receipt BLOCKED "$PLAN_SHA" "$PLAN_URL" "download failed: $NAME"; echo "BLOCKED $NAME"; exit $EXIT_BLOCKED; }
    continue
  fi
  DEST_PATH="$WS/$DEST"
  if [ "$FROM_CACHE" -eq 0 ] && ! verify_artifact "$TMP" "$SHA" "$BYTES"; then
    FAILURES=$((FAILURES + 1))
    rm -f "$TMP"
    echo "$TYPE $NAME FAIL hash" >> "$RESULTS"
    [ "$REQUIRED" = "1" ] && { write_receipt BLOCKED "$PLAN_SHA" "$PLAN_URL" "hash failed: $NAME"; echo "BLOCKED $NAME"; exit $EXIT_BLOCKED; }
    continue
  fi
  mkdir -p "$(dirname "$DEST_PATH")"
  if [ "$TYPE" = "repo" ]; then
    STAGE="$STAGING/$NAME.extract"
    rm -rf "$STAGE"
    mkdir -p "$STAGE"
    if ! tar -xf "$TMP" -C "$STAGE" < /dev/null; then
      FAILURES=$((FAILURES + 1))
      echo "$TYPE $NAME FAIL tar" >> "$RESULTS"
      [ "$REQUIRED" = "1" ] && { write_receipt BLOCKED "$PLAN_SHA" "$PLAN_URL" "tar failed: $NAME"; echo "BLOCKED $NAME"; exit $EXIT_BLOCKED; }
      continue
    fi
    if [ -e "$DEST_PATH" ]; then
      STAMP="$(date +%Y%m%d%H%M%S)"
      SEQ=0
      while [ -e "$LKG/$NAME-$STAMP-$(printf '%03d' "$SEQ")" ]; do
        SEQ=$((SEQ + 1))
      done
      mv "$DEST_PATH" "$LKG/$NAME-$STAMP-$(printf '%03d' "$SEQ")"
    fi
    mv "$STAGE" "$DEST_PATH"
    echo "$COMMIT $RELEASE" > "$DEST_PATH/.ark_version"
    if [ "$FROM_CACHE" -eq 0 ] && [ -n "$SHA" ]; then
      cp "$TMP" "$CACHE/$NAME-$SHA.tar" 2>/dev/null || true
    fi
  else
    if [ -f "$DEST_PATH" ]; then
      cp "$DEST_PATH" "$DEST_PATH.bak"
    fi
    mv "$TMP" "$DEST_PATH"
    if [ -n "$MODE" ]; then
      chmod "$MODE" "$DEST_PATH" 2>/dev/null || echo "$TYPE $NAME WARN chmod $MODE" >> "$RESULTS"
    fi
  fi
  [ "$FROM_CACHE" -eq 0 ] && rm -f "$TMP"
  echo "$TYPE $NAME PASS $SHA" >> "$RESULTS"
done < "$ITEMS"

prune_artifacts() {
  # mode=name: snapshots are <repo>-<stamp>-<seq>, so name order is exact even
  # when two syncs finish inside the same second. mode=time: content-addressed
  # cache files, where mtime is the only ordering.
  root="$1"; pattern="$2"; keep="$3"; mode="${4:-time}"
  [ -d "$root" ] || return 0
  if [ "$mode" = "name" ]; then
    victims="$(ls -1d "$root"/$pattern 2>/dev/null | sort -r | tail -n +$((keep + 1)))"
  else
    victims="$(ls -1dt "$root"/$pattern 2>/dev/null | tail -n +$((keep + 1)))"
  fi
  [ -n "$victims" ] || return 0
  printf '%s\n' "$victims" | while read -r victim; do
    [ -n "$victim" ] && rm -rf "$victim"
  done
}

for name in $REPO_NAMES; do
  prune_artifacts "$LKG" "$name-*" 1 name
  prune_artifacts "$CACHE" "$name-*" 3
done
prune_artifacts "$STAGING" "*.extract" 3

echo "$PLAN_SHA" > "$MARKER"
if [ "$FAILURES" -eq 0 ] && [ "$RUNTIME_LOCK" = "mismatch" ]; then
  write_receipt PARTIAL "$PLAN_SHA" "$PLAN_URL" "items=$COUNT complete runtime mismatch" "$RESULTS"
  write_last_sync "$PLAN_SHA" "$RELEASE" "$COMMITS"
  echo "PARTIAL $RELEASE runtime=$RUNTIME_VERSION lock=$RUNTIME_LOCK hint=runtime bootstrap"
  exit $EXIT_PARTIAL
fi
if [ "$FAILURES" -eq 0 ]; then
  write_receipt PASS "$PLAN_SHA" "$PLAN_URL" "items=$COUNT complete" "$RESULTS"
  write_last_sync "$PLAN_SHA" "$RELEASE" "$COMMITS"
  echo "PASS $RELEASE"
  exit $EXIT_OK
fi
write_receipt PARTIAL "$PLAN_SHA" "$PLAN_URL" "items=$COUNT failures=$FAILURES" "$RESULTS"
echo "PARTIAL $RELEASE"
exit $EXIT_PARTIAL
