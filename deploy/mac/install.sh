#!/usr/bin/env bash
# 把 kg-hub 在 Mac 上的常驻/定时服务定义装到 launchd。
#
# ## 为什么这些东西要进仓库
#
# 2026-09-10 盘点发现：这 6 个服务的定义**只活在一台机器的
# ~/Library/LaunchAgents/ 里**，仓库里一个字都没有（`capsule-watch` 连名字都没在
# 代码里出现过）。后果是——谁存在、多久跑一次、带什么参数，全靠口口相传；这台 Mac
# 挂了就得凭记忆重建；改一次调度没人 review 也没有历史。
#
# 脚本本身一直在 git 里，缺的是**服务定义**这一半。这个目录补的就是那一半。
#
# ## 为什么是模板而不是直接放 plist
#
# 装好的 plist 里写死了 `/Users/mac/...`，而且 `capsule-watch` 那份里**明文存着飞书
# webhook**。直接提交等于把机密写进仓库。所以路径用占位符、机密用 `@VAR@` 占位，
# 安装时才渲染：
#
#   __CODE__     发布产物目录（`~/.local/share/kg-hub/current`）—— 生产的代码来源
#   __VENV__     解释器环境，在产物之外（它是环境不是代码，不进 git archive）
#   __GITREPO__  开发工作树。**只有漂移巡检用得上**，而且是作为输入数据：
#                它的职责就是比对 git 仓库，而发布产物里没有 .git
#   __HOME__     $HOME
#
# 2026-09-20 之前这里是 `__REPO__` 一路渲染成开发工作树 —— 那等于「装好了」就是
# 「把生产指回开发目录」，分支因此不可用（准则 20）。
#
# ## 用法
#
#   deploy/mac/install.sh            # 渲染并安装全部（会重载服务）
#   deploy/mac/install.sh --check    # 只比对，不改任何东西 —— 用它发现手改漂移
#   deploy/mac/install.sh <label>…   # 只装指定的几个
#
# 机密从 `<repo>/.env`（0600、已 gitignore）或同名环境变量取。取不到就**拒绝安装
# 那一个**并说清缺什么——绝不装一个带着 `@VAR@` 字面量的坏 plist 上去。
set -euo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
AGENTS="$REPO/deploy/mac/agents"
# 生产跑的是**发布产物**，不是这棵开发工作树（准则 20）。
# 模板里 __CODE__ 渲染成产物目录、__VENV__ 渲染成产物外的解释器环境；
# 只有 __GITREPO__ 仍指工作树 —— 那是漂移巡检的**输入数据**（它要比对 git，
# 而产物里没有 .git），不是任何人的代码来源。
CODE="${KG_HUB_CODE_ROOT:-$HOME/.local/share/kg-hub/current}"
VENV="${KG_HUB_VENV:-$HOME/.local/share/kg-hub/venv}"
# **不能用 `$REPO`（install.sh 自己在哪个检出里）当默认值。**
# 2026-09-20：`$REPO` 在主工作树里恰好等于机器上该装的那个值，所以一直没人发现。
# 换个 worktree 就不等了 —— 而现在的纪律恰恰是「在独立 worktree 上检出 origin/main、
# 在那里跑全量再发布」。后果有两层：
#   1. `--check` 在任何非主工作树里必红，而那个红与机器状态无关，正好淹掉它本该抓的真漂移
#   2. **更要紧**：谁要是从一个临时发布 worktree 跑了一次 install.sh，漂移巡检就被
#      永久指向那个临时目录 —— 而它随后会被删掉。失效方式是安静的：巡检照跑、照报绿。
#
# 漂移巡检要比对的是**这台机器约定的那棵 git 工作树**，不是「谁碰巧执行了安装」。
# `--git-common-dir` 在 linked worktree 里返回的是主工作树的 .git，正好是这个语义。
# 不是 git 检出时（比如从 tar 解出来跑）回落到 ${REPO} ，保持原行为。
GITREPO="${KG_HUB_GIT_REPO:-}"
if [ -z "$GITREPO" ]; then
  common=$(cd "$REPO" && git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)
  if [ -n "$common" ]; then
    GITREPO=$(dirname "$common")
  else
    # 不是 git 检出 —— 最典型的就是**从发布产物里跑**（`git archive` 不带 .git）。
    #
    # 此前这里悄悄回落到 ${REPO} （= 产物目录），后果是两条假红：
    #     ✗ capsule-watch：缺机密（去产物目录找 .env，那儿没有）
    #     ✗ source-drift：机器上的与仓库里的不一致（--repo 指向了产物）
    # 而机器上其实什么都没错。**用一个错的值静静地跑下去，比停下来糟。**
    #
    # 这里没有正确的默认值可猜：产物里没有任何线索指向那棵工作树。
    # 所以要么调用方给 KG_HUB_GIT_REPO，要么停。
    echo "错误：$REPO 不是 git 检出（多半是从发布产物里跑的），" >&2
    echo "      而漂移巡检需要知道这台机器约定的那棵 git 工作树。" >&2
    echo "      请从 git 检出里跑，或显式指定：KG_HUB_GIT_REPO=/path/to/kg-hub $0 $*" >&2
    exit 2
  fi
fi
TARGET="$HOME/Library/LaunchAgents"
# 同上：`.env` 是**这台机器的配置数据**，住在约定的那棵工作树里。
# 用 $REPO 的话，从任何 worktree 跑 --check 都会报「缺机密」—— 而机器上其实配好了。
# 2026-09-20 实测：那正是 capsule-watch 那一格红的原因。
ENV_FILE="${KG_HUB_ENV_FILE:-$GITREPO/.env}"
DOMAIN="gui/$(id -u)"

# launchd 的重载与 plist 校验由 fleet-ops 产物提供（准则 32：机制不能依赖被
# 安装方自己提供）。**库不在就直接失败**，不回退到手写 bootout+bootstrap ——
# 回退等于把刚禁掉的那个竞态又放回来。
LAUNCHD_LIB="${FLEET_OPS_LAUNCHD_LIB:-$HOME/.local/share/fleet-ops/current/platform/darwin/launchd.sh}"
if [ ! -f "$LAUNCHD_LIB" ]; then
  echo "缺少 fleet-ops 的 launchd 库：$LAUNCHD_LIB" >&2
  echo "  先装 fleet-ops： sh ~/work-ai/fleet-ops/platform/darwin/install.sh" >&2
  exit 1
fi
# shellcheck source=/dev/null
. "$LAUNCHD_LIB"

mode=install
labels=()
for arg in "$@"; do
  case "$arg" in
    --check) mode=check ;;
    --help|-h) sed -n '1,30p' "$0"; exit 0 ;;
    *) labels+=("$arg") ;;
  esac
done

say() { printf '%s\n' "$*" >&2; }

# Mac 配置独立于 NAS。只查模式，不执行 .env；在渲染、读 webhook 或重载前拦截。
retired=$(python3 -B "$REPO/deploy/mac/plan_b.py" install-policy "$ENV_FILE") || exit 2
is_retired() {
  [ -n "$retired" ] && [[ " $retired " = *" $1 "* || "$1" = com.kg-hub.campaign-recovery.* ]]
}
if [ "$mode" = install ] && [ ${#labels[@]} -gt 0 ]; then
  for requested in "${labels[@]}"; do
    if is_retired "$requested"; then
      say "  ✗ 方案 B 禁止安装停用的后台任务，本次未重载任何服务"
      exit 2
    fi
  done
fi

# 机密：环境变量优先，其次 .env。两边都没有就让调用方自己判断怎么办。
secret() {
  local name=$1 value
  value=${!name:-}
  if [ -z "$value" ] && [ -f "$ENV_FILE" ]; then
    value=$(grep "^$name=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"')
  fi
  printf '%s' "$value"
}

render() {
  # 占位替换顺序要紧：替换出来的路径本身含有 ${HOME}，先替 __HOME__ 会把
  # 后续替换出来的路径再替一次。这几个都是整串占位符、互不包含，所以安全；
  # __HOME__ 放最后只是为了万一。
  local file=$1 text
  text=$(sed -e "s|__CODE__|$CODE|g" -e "s|__VENV__|$VENV|g" \
             -e "s|__GITREPO__|$GITREPO|g" -e "s|__HOME__|$HOME|g" "$file")
  # 机密占位
  local missing=()
  while IFS= read -r name; do
    local value
    value=$(secret "$name")
    if [ -z "$value" ]; then missing+=("$name"); continue; fi
    text=${text//@$name@/$value}
  done < <(grep -o '@[A-Z_][A-Z0-9_]*@' "$file" | tr -d '@' | sort -u)
  if [ ${#missing[@]} -gt 0 ]; then
    say "  ✗ $(basename "$file")：缺机密 ${missing[*]}（放进 $ENV_FILE 或导出同名环境变量）"
    return 1
  fi
  printf '%s\n' "$text"
}

rc=0
shopt -s nullglob
# 不限 com.kg-hub.* 前缀：这台 Mac 上要管的服务不都姓 kg-hub。
# com.claude-mem.worker 就是一例 —— 它的 label 必须保持 claude-mem 自己的
# 那个名字，否则插件将来重装一份同名 job，两个 job 会各起一份 worker。
for template in "$AGENTS"/com.*.plist "$REPO"/deploy/mac/optional/com.*.plist; do
  [ -f "$template" ] || continue
  case "$template" in */optional/*) [ ${#labels[@]} -gt 0 ] || continue ;; esac
  label=$(basename "$template" .plist)
  if [ ${#labels[@]} -gt 0 ]; then
    printf '%s\n' "${labels[@]}" | grep -qx "$label" || continue
  fi
  installed="$TARGET/$label.plist"

  if is_retired "$label"; then
    if [ -e "$installed" ] || [ -L "$installed" ]; then
      say "  ✗ ${label} 仍有本机定义，未卸载或重载，请独立核查加载状态"
      rc=1
    else
      say "  - ${label} 已排除安装，加载状态另行核查"
    fi
    continue
  fi

  if ! rendered=$(render "$template"); then rc=1; continue; fi

  if [ "$mode" = check ]; then
    if [ ! -f "$installed" ]; then
      say "  ✗ ${label}：仓库里有，机器上没装"; rc=1
    elif printf '%s\n' "$rendered" | diff -q - "$installed" >/dev/null 2>&1; then
      say "  ✓ $label"
    else
      # 手改过 plist 而没回写仓库 —— 这正是「各种版本互相冲突」的起点。
      say "  ✗ ${label}：机器上的与仓库里的不一致"
      printf '%s\n' "$rendered" | diff -u "$installed" - | sed -n '3,12p' >&2
      rc=1
    fi
    continue
  fi

  mkdir -p "$TARGET"
  tmp=$(mktemp "$TARGET/.$label.XXXXXX")
  printf '%s\n' "$rendered" > "$tmp"
  chmod 600 "$tmp"
  # 校验用真解析器，不用 plutil -lint —— 后者对一份非法 plist 报过「合法」
  # （XML 注释里出现 `--`），而 python 的 plistlib 当场拒绝（准则 27）。
  # launchd_label 本身就是一次 plistlib 解析，校验和取 Label 一次做完。
  # 位置不变：**先验再就位**，非法的那份不许 mv 进 ${installed}。
  actual_label=$(launchd_label "$tmp") || { say "  ✗ ${label}：渲染出的 plist 不合法"; rm -f "$tmp"; rc=1; continue; }
  if [ -n "$retired" ] && [ "$actual_label" != "$label" ]; then
    say "  ✗ ${label} 模板名和实际 Label 不一致，拒绝重载"
    rm -f "$tmp"; rc=1; continue
  fi
  mv -f "$tmp" "$installed"
  # 重载走 fleet-ops 的公共实现：bootout 返回**不等于**作业已退干净，
  # 紧跟着 bootstrap 会失败且不重试，结果是旧的已卸、新的没装
  # （准则 29 的推论，fleet-ops T-0142：批量切 4 个作业时四个全灭）。
  launchd_reload "$installed" \
    || { say "  ✗ ${label}：重载失败（原因见上）"; rc=1; continue; }
  say "  ✓ $label 已安装并重载"
done

[ "$mode" = check ] && [ $rc -eq 0 ] && say "机器上的服务定义与仓库一致"
exit $rc
