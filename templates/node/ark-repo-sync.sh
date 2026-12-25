#!/bin/sh
# NoahsArk 仓库同步与版本门禁（Linux 节点，OSS→bundle→git）
#
# D：OSS tarball 优先，校验 tarball 与逐文件 bytes/sha256，staging 后替换
# C：D 失败时下载 git bundle，校验 sha256 后 clone
# A：仅 ARK_ALLOW_GIT=1 时作为最后兜底，不在日常同步使用
#
# 用法：
#   sh ark-repo-sync.sh                  # 同步默认仓库
#   sh ark-repo-sync.sh lstest ark-kb    # 指定仓库
#   sh ark-repo-sync.sh --check          # 只校验不拉取
#   sh ark-repo-sync.sh --force          # 忽略当天去重，强制复查
#   sh ark-repo-sync.sh --install-task   # 注册 cron 每 30 分钟触发（脚本内部按天去重）
#
# 退出码：0 通过；2 A/C 均失败；4 索引不可读；5 缺少 git

set -u

WORKSPACE="${ARK_WORKSPACE:-$HOME/workspace}"
INDEX_URL="${ARK_INDEX_URL:-https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/index.json}"
REPO_BASE="${ARK_REPO_BASE:-https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/repos}"
LOG_DIR="$WORKSPACE/logs"
LOG_FILE="$LOG_DIR/repo-sync.log"
REPOS_ROOT="$WORKSPACE/repos"
CACHE_ROOT="$REPOS_ROOT/_cache"

CHECK_ONLY=0
FORCE=0
INSTALL_TASK=0
REPOS=""

for arg in "$@"; do
    case "$arg" in
        --check) CHECK_ONLY=1 ;;
        --force) FORCE=1 ;;
        --install-task) INSTALL_TASK=1 ;;
        -*) echo "unknown flag: $arg" >&2; exit 64 ;;
        *) REPOS="$REPOS $arg" ;;
    esac
done
[ -z "$REPOS" ] && REPOS="ark-node lstest burner usb-tree"

mkdir -p "$LOG_DIR" "$REPOS_ROOT" "$CACHE_ROOT"

log() {
    line="$(date '+%Y-%m-%d %H:%M:%S') $*"
    echo "$line"
    echo "$line" >> "$LOG_FILE"
}

command -v git >/dev/null 2>&1 || { log "FATAL git-not-installed"; exit 5; }
command -v python3 >/dev/null 2>&1 || { log "FATAL python3-not-installed"; exit 5; }

SELF_PATH="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")"
TOOLS_MANIFEST_URL="${ARK_TOOLS_MANIFEST:-https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/tools/manifest.json}"

self_update() {
    [ "${ARK_SKIP_SELF_UPDATE:-0}" = "1" ] && return 0
    [ "$CHECK_ONLY" -eq 1 ] && return 0
    [ -f "$SELF_PATH" ] || return 0
    meta="$(mktemp)"
    if ! curl -fsS --max-time 20 "$TOOLS_MANIFEST_URL" -o "$meta"; then
        log "SELF-UPDATE skipped: manifest unavailable"
        rm -f "$meta"
        return 0
    fi
    want="$(python3 - "$meta" ark-repo-sync.sh <<'PY'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("")
    raise SystemExit(0)
for item in data.get("tools") or []:
    if item.get("name") == sys.argv[2]:
        print(item.get("sha256") or "", item.get("url") or "")
        break
PY
)"
    rm -f "$meta"
    set -- $want
    want_sha="${1:-}"
    want_url="${2:-}"
    [ -n "$want_sha" ] && [ -n "$want_url" ] || return 0
    have_sha="$(sha256sum "$SELF_PATH" | awk '{print $1}')"
    [ "$have_sha" = "$want_sha" ] && return 0
    tmp="$SELF_PATH.new.$$"
    if ! curl -fsS --max-time 60 "$want_url" -o "$tmp"; then
        log "SELF-UPDATE download failed"
        rm -f "$tmp"
        return 0
    fi
    if [ "$(sha256sum "$tmp" | awk '{print $1}')" != "$want_sha" ]; then
        log "SELF-UPDATE sha-mismatch skipped"
        rm -f "$tmp"
        return 0
    fi
    chmod 755 "$tmp" 2>/dev/null || true
    mv "$tmp" "$SELF_PATH" 2>/dev/null || { log "SELF-UPDATE replace failed"; rm -f "$tmp"; return 0; }
    log "SELF-UPDATE ${have_sha%????????????} -> ${want_sha%????????????} (applies next run)"
}

self_update

STATE_FILE="$REPOS_ROOT/last_sync.json"
TODAY="$(date '+%Y-%m-%d')"
if [ "$CHECK_ONLY" -eq 0 ] && [ "$FORCE" -eq 0 ]; then
    missing=0
    for name in $REPOS; do
        [ -d "$REPOS_ROOT/$name" ] || missing=1
    done
    if [ "$missing" -eq 0 ] && [ -f "$STATE_FILE" ] \
        && grep -q "\"date\"[[:space:]]*:[[:space:]]*\"$TODAY\"" "$STATE_FILE"; then
        log "SKIP already-synced-today $TODAY (use --force to re-check)"
        exit 0
    fi
fi

META_JSON="$(mktemp)"
if ! curl -fsS --max-time 30 "$INDEX_URL" -o "$META_JSON"; then
    log "FATAL index-unreadable: $INDEX_URL"
    rm -f "$META_JSON"
    exit 4
fi

pin_of() {
    python3 - "$META_JSON" "git.$1" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
for item in data.get("items", []):
    if item.get("id") == sys.argv[2]:
        print(item.get("source_commit") or "", item.get("source_repo") or "")
        break
PY
}

install_task() {
    if ! command -v crontab >/dev/null 2>&1; then
        log "INSTALL-TASK skipped (no crontab)"
        return 0
    fi
    entry="*/30 * * * * ARK_WORKSPACE=$WORKSPACE sh $WORKSPACE/tools/ark-repo-sync.sh >> $LOG_FILE 2>&1"
    if crontab -l 2>/dev/null | grep -q "ark-repo-sync.sh"; then
        log "INSTALL-TASK already-present"
    else
        (crontab -l 2>/dev/null; echo "$entry") | crontab -
        log "INSTALL-TASK added: $entry"
    fi
}

try_channel_a() {
    path="$1"; url="$2"; pinned="$3"
    i=1
    while [ "$i" -le 3 ]; do
        if [ -d "$path/.git" ]; then
            git -C "$path" fetch --depth 1 --quiet origin "$pinned" >/dev/null 2>&1 \
                && git -C "$path" -c advice.detachedHead=false checkout --quiet "$pinned" >/dev/null 2>&1
            rc=$?
        else
            rm -rf "$path"
            git -c http.version=HTTP/1.1 clone --depth 1 --quiet "$url" "$path" >/dev/null 2>&1
            rc=$?
            if [ "$rc" -eq 0 ]; then
                git -C "$path" -c advice.detachedHead=false checkout --quiet "$pinned" >/dev/null 2>&1
                rc=$?
            fi
        fi
        if [ "$rc" -eq 0 ] && [ "$(git -C "$path" rev-parse HEAD 2>/dev/null)" = "$pinned" ]; then
            return 0
        fi
        log "  A try$i failed rc=$rc"
        sleep $((3 * i))
        i=$((i + 1))
    done
    return 1
}

try_channel_c() {
    name="$1"; path="$2"; pinned="$3"
    meta_url="$REPO_BASE/$name/latest.json"
    json="$(mktemp)"
    if ! curl -fsS --max-time 30 "$meta_url" -o "$json"; then
        log "  C meta-unavailable: $meta_url"
        rm -f "$json"
        return 1
    fi
    commit="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("commit",""))' "$json")"
    bundle="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("bundle",""))' "$json")"
    want_sha="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("sha256",""))' "$json")"
    rm -f "$json"

    if [ "$commit" != "$pinned" ]; then
        log "  C meta-commit-mismatch meta=$commit pinned=$pinned"
        return 1
    fi
    cache="$CACHE_ROOT/$bundle"
    if [ ! -f "$cache" ]; then
        if ! curl -fsS --max-time 180 "$REPO_BASE/$name/$bundle" -o "$cache"; then
            log "  C download-failed"
            return 1
        fi
    fi
    got_sha="$(sha256sum "$cache" | awk '{print $1}')"
    if [ "$got_sha" != "$want_sha" ]; then
        log "  C sha-mismatch"
        rm -f "$cache"
        return 1
    fi
    rm -rf "$path"
    git clone --quiet "$cache" "$path" >/dev/null 2>&1 || { log "  C clone-failed"; return 1; }
    git -C "$path" -c advice.detachedHead=false checkout --quiet "$pinned" >/dev/null 2>&1 \
        || { log "  C checkout-failed"; return 1; }
    [ "$(git -C "$path" rev-parse HEAD 2>/dev/null)" = "$pinned" ]
}

verify_tree() {
    python3 - "$1" "$2" <<'PY'
import hashlib, json, os, sys
meta = json.load(open(sys.argv[2], encoding="utf-8"))
root = sys.argv[1]
for item in meta.get("files") or []:
    rel = str(item.get("path") or "").replace("\\", "/")
    target = os.path.join(root, rel)
    if not os.path.isfile(target):
        print("missing:" + rel); sys.exit(1)
    if os.path.getsize(target) != int(item.get("bytes", -1)):
        print("bytes:" + rel); sys.exit(1)
    digest = hashlib.sha256(open(target, "rb").read()).hexdigest()
    if digest != str(item.get("sha256") or "").lower():
        print("sha256:" + rel); sys.exit(1)
sys.exit(0)
PY
}

try_channel_d() {
    name="$1"; path="$2"; pinned="$3"
    meta_url="$REPO_BASE/$name/latest.json"
    json="$(mktemp)"
    if ! curl -fsS --max-time 30 "$meta_url" -o "$json"; then
        log "  D meta-unavailable: $meta_url"
        rm -f "$json"
        return 1
    fi
    commit="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("commit",""))' "$json")"
    tarball="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("tarball",""))' "$json")"
    want_sha="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1],encoding="utf-8")).get("tarball_sha256",""))' "$json")"
    if [ "$commit" != "$pinned" ] || [ -z "$tarball" ] || [ -z "$want_sha" ]; then
        log "  D meta-mismatch meta=$commit pinned=$pinned"
        rm -f "$json"
        return 1
    fi
    if [ -f "$path/.ark_version" ] && [ "$(cat "$path/.ark_version" 2>/dev/null)" = "$pinned" ]; then
        if verify_tree "$path" "$json" >/dev/null 2>&1; then
            log "  D up-to-date (manifest verified)"
            rm -f "$json"
            return 0
        fi
        log "  D local files missing/mismatched; repairing"
    fi
    if [ "$CHECK_ONLY" -eq 1 ]; then
        rm -f "$json"
        return 1
    fi
    cache="$CACHE_ROOT/$tarball"
    if [ ! -f "$cache" ] || [ "$(sha256sum "$cache" | awk '{print $1}')" != "$want_sha" ]; then
        rm -f "$cache"
        if ! curl -fsS --max-time 180 "$REPO_BASE/$name/$tarball" -o "$cache"; then
            log "  D download-failed"
            rm -f "$json"
            return 1
        fi
    fi
    if [ "$(sha256sum "$cache" | awk '{print $1}')" != "$want_sha" ]; then
        log "  D sha-mismatch"
        rm -f "$cache" "$json"
        return 1
    fi
    staging="$path.staging.$$"
    rm -rf "$staging"; mkdir -p "$staging"
    if ! tar -xzf "$cache" -C "$staging" >/dev/null 2>&1; then
        log "  D extract-failed"
        rm -rf "$staging" "$json"
        return 1
    fi
    if ! verify_tree "$staging" "$json" >/dev/null 2>&1; then
        log "  D file-manifest-failed"
        rm -rf "$staging" "$json"
        return 1
    fi
    lkg="$(dirname "$path")/.lkg"
    mkdir -p "$lkg"
    if [ -e "$path" ]; then
        mv "$path" "$lkg/$name-$(date '+%Y%m%d-%H%M%S')"
    fi
    if ! mv "$staging" "$path"; then
        log "  D install-failed"
        rm -rf "$staging" "$json"
        return 1
    fi
    echo "$pinned" > "$path/.ark_version"
    rm -f "$json"
    return 0
}

failed=0
for name in $REPOS; do
    read -r pinned slug <<EOF
$(pin_of "$name")
EOF
    if [ -z "${pinned:-}" ] || [ -z "${slug:-}" ]; then
        log "SKIP $name (no git.$name in index)"
        continue
    fi

    path="$REPOS_ROOT/$name"
    if [ -d "$path/.git" ]; then
        head="$(git -C "$path" rev-parse HEAD 2>/dev/null)"
        if [ "$head" = "$pinned" ]; then
            log "OK $name ${pinned%????????} (already)"
            continue
        fi
        if [ "$CHECK_ONLY" -eq 1 ]; then
            log "FAIL $name stale head=${head%????????} pinned=${pinned%????????}"
            failed=$((failed + 1))
            continue
        fi
    elif [ -f "$path/.ark_version" ] && [ "$(cat "$path/.ark_version" 2>/dev/null)" = "$pinned" ]; then
        # Package repos are verified against the OSS file manifest by channel D.
        :
    elif [ "$CHECK_ONLY" -eq 1 ]; then
        log "FAIL $name missing $path"
        failed=$((failed + 1))
        continue
    fi

    channel="D"
    if ! try_channel_d "$name" "$path" "$pinned"; then
        if [ "$CHECK_ONLY" -eq 1 ]; then
            log "FAIL $name needs-update"
            failed=$((failed + 1))
            continue
        fi
        log "  -> fallback to C for $name"
        channel="C"
        if ! try_channel_c "$name" "$path" "$pinned"; then
            if [ "${ARK_ALLOW_GIT:-0}" = "1" ]; then
                log "  -> fallback to A for $name (explicit ARK_ALLOW_GIT=1)"
                channel="A"
                if ! try_channel_a "$path" "https://github.com/$slug.git" "$pinned"; then
                    log "FAIL $name all-channels-failed"
                    failed=$((failed + 1))
                    continue
                fi
            else
                log "FAIL $name OSS-and-bundle-failed (git disabled)"
                failed=$((failed + 1))
                continue
            fi
        fi
    fi
    echo "$pinned" > "$path/.ark_version"
    log "OK $name ${pinned%????????} via $channel -> $path"
done

rm -f "$META_JSON"

prune_artifacts() {
    root="$1"; pattern="$2"; keep="$3"
    [ -d "$root" ] || return 0
    ls -1dt "$root"/$pattern 2>/dev/null | tail -n +$((keep + 1)) | while read -r victim; do
        [ -n "$victim" ] && rm -rf "$victim"
    done
}

for name in $REPOS; do
    prune_artifacts "$REPOS_ROOT/.lkg" "$name-*" 1
    prune_artifacts "$CACHE_ROOT" "$name-*" 3
done

if [ "$INSTALL_TASK" -eq 1 ]; then
    install_task
fi

if [ "$failed" -gt 0 ]; then
    log "GATE BLOCKED_STALE_REPO failed=$failed"
    exit 2
fi
{
    printf '{\n  "date": "%s",\n  "repos": {\n' "$TODAY"
    first=1
    for name in $REPOS; do
        version_file="$REPOS_ROOT/$name/.ark_version"
        [ -f "$version_file" ] || continue
        [ "$first" -eq 1 ] || printf ',\n'
        first=0
        printf '    "%s": "%s"' "$name" "$(tr -d '\r\n' < "$version_file")"
    done
    printf '\n  }\n}\n'
} > "$STATE_FILE"
log "GATE PASS"
exit 0
