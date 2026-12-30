"""Mac 本机服务定义进仓库后的几条硬约束。

2026-09-10 盘点：这 6 个 launchd 服务的定义只活在一台机器的
`~/Library/LaunchAgents/` 里，仓库里一个字都没有——`capsule-watch` 连名字都没在
代码里出现过。脚本一直在 git 里，缺的是「应该跑什么」这一半。

补进来时踩到一个真坑：`capsule-watch.plist` 里**明文存着飞书 webhook**。所以进
仓库的是模板，不是 plist 本身。这套测试钉住模板别再把机密和绝对路径带回去。
"""
from __future__ import annotations

import plistlib
import re
import os
import shutil
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTS = ROOT / "deploy" / "mac" / "agents"
INSTALL = ROOT / "deploy" / "mac" / "install.sh"
SHARED_REQUIREMENTS = ROOT / "deploy" / "nas" / "requirements.txt"
README = ROOT / "deploy" / "mac" / "README.md"

EXPECTED = {
    "com.kg-hub.capsule-watch", "com.kg-hub.capture-probe",
    "com.kg-hub.claude-mem-guard",
    "com.kg-hub.claude-mem-upgrade-acceptance",
    "com.kg-hub.feedback-digest",
    # 每周日 09:40 推观测分诊摘要（过滤效果、高/低价值保留率、省下的 token），顺带补推漏掉的战役打满通知。
    "com.kg-hub.triage-digest",
    # weekly-report 已于 2026-10-14 迁到 NAS 的 weekly_report 容器（T-0269）。
    # 日更的源码漂移巡检：查 NAS 上跑的源码是不是等于 git 里的某个 commit。
    "com.kg-hub.source-drift",
    # 不姓 kg-hub 但同样由本仓库管：保留 claude-mem 自己的 label，这样装上去是
    # **替换**插件那份、而不是与它并存（并存会有两个 job 各起一份 worker）。
    "com.claude-mem.worker",
    "com.claude-mem.capture-next",
    "com.kg-hub.claude-mem-dual-ingest",
}
SECRETISH = re.compile(r"open\.feishu\.cn/open-apis/bot|xox[bp]-|Bearer\s+\S|[A-Za-z0-9_-]{32,}")


class TemplateTests(unittest.TestCase):
    def templates(self):
        # 与 install.sh 的扫描范围一字不差。写窄了的后果很隐蔽：新模板照样被
        # 安装，却逃过下面所有安全断言（无机密、无绝对路径、plist 合法）。
        return sorted(AGENTS.glob("com.*.plist")) + sorted((ROOT / "deploy/mac/optional").glob("com.*.plist"))

    def test_every_known_service_is_tracked(self):
        got = {p.stem for p in self.templates()}
        self.assertEqual(got, EXPECTED,
                         "机器上跑着但仓库里没有的服务，就是下一个没人知道的黑箱")

    def test_no_secret_survives_into_the_repo(self):
        # capsule-watch 原本明文存着飞书 webhook。
        for path in self.templates():
            with self.subTest(agent=path.stem):
                text = path.read_text("utf-8")
                self.assertIsNone(SECRETISH.search(text), f"{path.name} 里疑似有机密")
                for name in re.findall(r"<key>([A-Z_]*(?:TOKEN|SECRET|WEBHOOK|PASSWORD)[A-Z_]*)</key>", text):
                    value = re.search(rf"<key>{name}</key>\s*<string>([^<]*)</string>", text)
                    if value:
                        self.assertRegex(value.group(1), r"^@[A-Z_]+@$",
                                         f"{name} 必须是占位符，不能是真值")

    def test_no_machine_specific_absolute_path(self):
        # 写死 /Users/<某人> 的模板换台机器就废了。
        for path in self.templates():
            with self.subTest(agent=path.stem):
                self.assertNotIn("/Users/", path.read_text("utf-8"))

    def test_templates_are_valid_plists_once_rendered(self):
        for path in self.templates():
            with self.subTest(agent=path.stem):
                text = path.read_text("utf-8")
                for name, value in (("__CODE__", "/code"), ("__VENV__", "/venv"),
                                    ("__GITREPO__", "/repo"), ("__HOME__", "/home")):
                    text = text.replace(name, value)
                text = re.sub(r"@[A-Z_]+@", "x", text)
                document = plistlib.loads(text.encode("utf-8"))
                self.assertEqual(document["Label"], path.stem,
                                 "Label 必须与文件名一致，否则 launchctl 装到别的名下")
                self.assertTrue(document.get("ProgramArguments"))


    def test_code_comes_from_the_release_not_the_worktree(self):
        """准则 20 的机器检查：脚本和解释器都不许来自开发工作树。

        2026-09-19 盘点时 Mac 侧 14 个作业**全部**指向工作树，而准则当时已经写好
        了 —— 不参与判断的准则会被绕过。后果是三类实测事故：分支上改了不生效
        （所有会话被迫在同一棵树上直接改生产）、脚本正被执行时被原地改写
        （sh 边读边执行、字节偏移错位崩溃，本仓库 a5325e0）、说不清线上是哪一版。
        """
        for path in self.templates():
            with self.subTest(agent=path.stem):
                text = path.read_text("utf-8")
                self.assertNotIn(
                    "__CODE__/spike-graphiti/.venv", text,
                    "解释器要用 __VENV__（产物之外的环境），不能从产物里取")
                argv = plistlib.loads(
                    _render_for_test(text).encode("utf-8"))["ProgramArguments"]
                for item in argv:
                    if item.endswith((".py", ".sh")) or item.endswith("/bin/python"):
                        self.assertFalse(
                            item.startswith("/repo"),
                            f"{path.stem} 的代码或解释器来自工作树：{item}")

    def test_the_worktree_path_only_appears_as_the_drift_checker_input(self):
        """工作树路径可以作为**数据**出现，但必须是报备过的那个开关的值。

        没有这一条，上面那条检查就能靠「把路径挪到下一个参数里」绕过去。
        目前只有一个正当用法：漂移巡检要比对 git 仓库，而发布产物里没有 .git ——
        仓库是它的输入，不是它的代码来源。
        """
        for path in self.templates():
            with self.subTest(agent=path.stem):
                argv = plistlib.loads(
                    _render_for_test(path.read_text("utf-8")).encode("utf-8")
                )["ProgramArguments"]
                for index, item in enumerate(argv):
                    if not str(item).startswith("/repo"):
                        continue
                    previous = argv[index - 1] if index else None
                    self.assertEqual(
                        previous, "--repo",
                        f"{path.stem} 第 {index} 个参数带工作树路径，前面却是 {previous!r}")

    def test_secrets_are_read_from_outside_the_release(self):
        """机密既不在 git 里也不在发布产物里，运行时必须显式指到产物外。

        guard 脚本默认读 `$SCRIPT_DIR/../.env` —— 那是工作树布局的假设，
        在发布产物里根本不存在，于是它会静默地拿不到 webhook。
        """
        guard = AGENTS / "com.kg-hub.claude-mem-guard.plist"
        document = plistlib.loads(
            _render_for_test(guard.read_text("utf-8")).encode("utf-8"))
        env = document.get("EnvironmentVariables") or {}
        self.assertIn("KG_HUB_ENV_FILE", env)
        self.assertFalse(str(env["KG_HUB_ENV_FILE"]).startswith(("/code", "/repo")),
                         "机密不该从发布产物或工作树里取")


def _render_for_test(text: str) -> str:
    for name, value in (("__CODE__", "/code"), ("__VENV__", "/venv"),
                        ("__GITREPO__", "/repo"), ("__HOME__", "/home")):
        text = text.replace(name, value)
    return re.sub(r"@[A-Z_]+@", "x", text)


def prepared_install_env(test):
    """Isolated installed fixture: a new schedule must be testable before deployment.

    Render paths against the canonical repository, independent of the caller's
    worktree. No real LaunchAgent or secret is read or changed by these tests.
    """
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    home = Path(temp.name)
    common = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=ROOT, text=True)
    canonical = str(Path(common.strip()).parent)
    code, venv = str(home / ".local/share/kg-hub/current"), str(home / ".local/share/kg-hub/venv")
    target = home / "Library/LaunchAgents"
    target.mkdir(parents=True)
    for path in TemplateTests().templates():
        text = path.read_text()
        for key, value in (("__CODE__", code), ("__VENV__", venv),
                           ("__GITREPO__", canonical), ("__HOME__", str(home))):
            text = text.replace(key, value)
        text = re.sub(r"@[A-Z_]+@", "fixture-value", text)
        (target / path.name).write_text(text.rstrip() + "\n")
    stub = home / "launchd.sh"
    stub.write_text("launchd_label() { echo com.stub.label; }\nlaunchd_reload() { return 0; }\n")
    # The full template set models a pre-retirement install. Only the drift
    # checker's path should refer to the real checkout, never its mode or secrets.
    config = home / ".env"
    config.write_text("")
    env = {**os.environ, "HOME": str(home), "KG_HUB_CODE_ROOT": code, "KG_HUB_VENV": venv,
           "KG_HUB_ENV_FILE": str(config),
           "FLEET_OPS_LAUNCHD_LIB": str(stub), "KG_HUB_FEISHU_WEBHOOK": "fixture-value"}
    env.pop("KG_HUB_GIT_REPO", None)
    env.pop("KG_HUB_PLAN_B", None)
    return env


class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        self.source = INSTALL.read_text("utf-8")
        # install.sh 现在 source fleet-ops 的 launchd 库（重载的等待逻辑一处实现，
        # 见 fleet-ops T-0142）。这里给一个桩，理由有两条：
        #   一、不给的话脚本在临时 HOME 下会因「库不在」提前退出，
        #      下面那些用例一个失败分支都走不到 —— 看着通过，其实什么都没验；
        #   二、不给桩而让它读本机真实安装的那份，等于把判据接到机器状态上，
        #      别的机器（或 fleet-ops 没装时）结果就不一样。
        # 真正的重载行为由 fleet-ops 自己的 9 条用例钉，不在这里重复。
        self._libdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._libdir.cleanup)
        stub = Path(self._libdir.name) / "launchd.sh"
        stub.write_text("launchd_label() { echo com.stub.label; }\n"
                        "launchd_reload() { return 0; }\n", encoding="utf-8")
        self.stub_lib = str(stub)
        prev = os.environ.get("FLEET_OPS_LAUNCHD_LIB")
        os.environ["FLEET_OPS_LAUNCHD_LIB"] = self.stub_lib
        self.addCleanup(lambda: (os.environ.__setitem__("FLEET_OPS_LAUNCHD_LIB", prev)
                                 if prev is not None
                                 else os.environ.pop("FLEET_OPS_LAUNCHD_LIB", None)))

    def test_install_renders_code_paths_to_the_release(self):
        """渲染目标必须是发布产物，不是 install.sh 自己所在的那棵树。

        原来 `__REPO__` 直接渲染成工作树路径 —— 于是「装好了」等于「把生产指回了
        开发目录」，而这正是准则 20 要消掉的东西。
        """
        render = [line for line in self.source.splitlines()
                  if "sed -e" in line or (line.strip().startswith("-e")
                                          and "__" in line)]
        self.assertTrue(render, "找不到渲染那几行")
        joined = "\n".join(render)
        self.assertIn("__CODE__", joined)
        self.assertIn("__VENV__", joined)
        # 只看渲染逻辑，不看注释：注释里提到旧占位符是讲历史，不是行为。
        self.assertNotIn("__REPO__", joined,
                         "还在把代码路径渲染成开发工作树")
        # 钉赋值那一行，不是"文件里出现过这个字符串"。
        # 第一版就写成了后者，而我自己刚在文件头的注释里写了同一串路径 ——
        # 于是把 CODE 改回 $REPO 的变异照样绿。**注释会替代码背书。**
        assignment = [line.strip() for line in self.source.splitlines()
                      if line.startswith("CODE=")]
        self.assertEqual(len(assignment), 1, f"CODE 赋值不止一处：{assignment}")
        self.assertIn(".local/share/kg-hub/current", assignment[0])
        self.assertNotIn("$REPO", assignment[0],
                         "CODE 指回了开发工作树")

    def test_has_a_drift_check_that_changes_nothing(self):
        # 「避免各种版本互相冲突」靠的就是这个：能发现有人手改了 plist 却没回写仓库。
        self.assertIn("--check", self.source)
        self.assertIn("机器上的与仓库里的不一致", self.source)

    def test_refuses_to_install_with_an_unresolved_secret(self):
        # 装一个带着 @VAR@ 字面量的 plist 上去，服务会以一种很难查的方式坏掉。
        self.assertIn("缺机密", self.source)

    def test_plist_用真解析器校验_且在就位之前(self):
        """保证有两半：**用会真正解析它的那个解析器**，且**先验再就位**。

        原来这条钉的是 `assertIn("plutil -lint")` —— 钉在实现字面量上。
        准则 27 记着 `plutil -lint` 对一份非法 plist 报过「合法」（XML 注释里
        出现 `--`），而 python 的 plistlib 当场拒绝。换成 plistlib 之后，
        **那条断言照样绿** —— 它被新写的那句「不用 plutil -lint，因为它报过
        假合法」的注释满足了。一条被意思相反的注释喂饱的断言，比没有更坏。

        所以这里钉两件可验证的事，都不看具体用了哪个命令名：
        校验必须由真解析器做（launchd_label 内部是 plistlib），
        且必须排在 `mv` 之前 —— 否则非法的那份已经躺在 $installed 里了。
        """
        self.assertNotRegex(self.source, r"^\s*plutil\s+-lint",
                            "plutil -lint 对非法 plist 报过「合法」（准则 27）")
        validate = self.source.index('launchd_label "$tmp"')
        move = self.source.index('mv -f "$tmp" "$installed"')
        self.assertLess(validate, move, "先 mv 再验 —— 非法的那份已经就位了")

    def test_重载走_fleet_ops_的公共实现(self):
        """原来这条钉的是 `bootout` 出现在 `bootstrap` 之前。

        那个顺序是对的但不够：**`bootout` 返回不等于作业已退干净**。
        2026-09-22 实测（fleet-ops T-0142）批量切 4 个作业，四个全部
        `Bootstrap failed`，旧的已卸、新的没装，停了约两分钟。前一天切单个
        没事 —— 人读输出的那点时间盖住了竞态。**一次只做一个时藏着的竞态，
        批量做就现形。**

        正确的等待逻辑只该有一处实现（这次的根因就是一行复制多份），
        所以这里钉「不自己发装载命令」而不是钉命令顺序。
        """
        hits = re.findall(r"launchctl\s+(bootstrap|load)\b", self.source)
        self.assertFalse(hits, (
            f"install.sh 自己发了 {sorted(set(hits))} —— 手写的那两行少了"
            f"「等旧作业退干净」。改用 fleet-ops 的 launchd_reload。"))
        self.assertIn("launchd_reload", self.source)
        self.assertIn("platform/darwin/launchd.sh", self.source)

    def test_no_variable_is_glued_to_a_cjk_character(self):
        """`$label：` 在非 UTF-8 locale 下会被读成变量名 `label\xef`。

        2026-09-20 实测：`--check` 的失败分支因此直接崩在
        `line 116: label\xef: unbound variable`。**这个 bug 在失败路径上藏了很久** ——
        只要机器和仓库一直一致，那几行就从没被执行过；这次把代码路径改成发布产物、
        第一次真出现不一致，它才冒出来。

        launchd 跑作业时的 locale 与人在终端里的不同，所以"我本地跑没事"说明不了
        任何事。CJK 相邻的展开一律写 `${var}`。
        """
        source = INSTALL.read_text("utf-8")
        glued = [line.strip() for line in source.splitlines()
                 if re.search(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7F]", line)]
        self.assertEqual(glued, [], f"变量紧贴非 ASCII 字符：{glued}")

    # 触发准则 31 那个缺陷的 locale。**C / 空 / 未设都不触发**，用它们跑等于没跑。
    # 决定性的是 UTF-8 的 LC_CTYPE：bash 3.2 在那之下才会把多字节字符的首字节
    # 吃进变量名。
    TRIGGERING_LOCALE = {"LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8"}

    def test_the_failure_branch_survives_the_locale_that_actually_breaks_it(self):
        """失败分支必须能在**会触发这个缺陷的** locale 下跑完，而不是自己崩掉。

        上一条钉的是写法，这一条钉的是**行为** —— 光看源码看不出 bash 会怎么解析。

        ⚠️ 这条用例此前是**双重落空**的：
        一、用 `LANG=C` 跑，而 **C 恰恰不触发**；
        二、调用的是 `--check com.kg-hub.does-not-exist`，实测输出
        「机器上的服务定义与仓库一致」、**退出 0** —— 它走的是成功路径，
        一个失败分支都没碰到。而准则 31 的全部要害就是「它只在失败路径上炸」。
        现在改用临时 HOME：仓库里每个 label 在那儿都没装，确定地走到
        `✗ …：仓库里有，机器上没装` 这一支，且不依赖本机状态。
        2026-09-21 变异验证当场证实：往失败分支插一处 `$label，`，
        「钉写法」那条红了，而这条照样 OK —— **一条自称在验行为、却对它要防的
        缺陷完全无感的用例，比没有用例更坏**：它让人以为这一半已经被看住了。

        同源的更大教训：agent 工具 shell 的 LANG 通常是空的，所以
        「我这儿跑过了」对 locale 相关的缺陷等于没验；而用户终端默认 UTF-8，
        同一个脚本在我这儿全绿、在人手上第一步就死（report-portal 实测 11 处）。
        """
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / "Library/LaunchAgents").mkdir(parents=True)
            config = Path(home) / ".env"
            config.write_text("")
            done = subprocess.run(
                ["bash", str(INSTALL), "--check"],
                capture_output=True, timeout=60,
                env={"PATH": "/usr/bin:/bin", "HOME": home,
                     "KG_HUB_ENV_FILE": str(config),
                     "FLEET_OPS_LAUNCHD_LIB": self.stub_lib,
                     **self.TRIGGERING_LOCALE})
        stderr = done.stderr.decode("utf-8", "replace")
        # 先确认真的**走到了**失败分支，再谈它有没有崩。
        # 不确认的话，一次「什么都没发生」会被读成「跑完了没崩」——
        # 这正是原用例的第二处落空。
        self.assertIn("✗", stderr,
                      f"没走到任何失败分支，这条用例什么都没验：{stderr[:200]}")
        self.assertNotIn("unbound variable", stderr)
        self.assertNotIn("\ufffd", stderr, "输出里有解不出来的字节")

    def test_the_chosen_locale_really_is_the_one_that_breaks_things(self):
        """钉住上一条用的 locale **真的会触发** —— 不然它随时可能悄悄变回永远绿。

        不是断言常量长什么样，是拿一段必然会崩的脚本真跑两次：
        触发档必须崩、C 档必须不崩。两边都断言，少一边就说明夹具本身有问题。
        """
        with tempfile.TemporaryDirectory() as tmp:
            boom = Path(tmp) / "boom.sh"
            boom.write_text('set -u\nSHA=abc\necho "发布 $SHA（完成）"\n',
                            encoding="utf-8")
            base = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}
            # errors="replace" 是必需的：bash 吐的是 `SHA\xef: unbound variable`，
            # 那个 \xef 正是被吃进变量名的首字节，不是合法 UTF-8。
            run = lambda env: subprocess.run(   # noqa: E731
                ["bash", str(boom)], capture_output=True, text=True,
                errors="replace", timeout=30, env=env)
            hot = run({**base, **self.TRIGGERING_LOCALE})
            cold = run({**base, "LC_ALL": "C"})
            self.assertIn("unbound variable", hot.stderr,
                          f"选的 locale 不触发这个病：{self.TRIGGERING_LOCALE}")
            self.assertNotIn("unbound variable", cold.stderr,
                             "对照组：C 本该不触发；不成立说明夹具有问题")

    def test_rendered_fixture_is_isolated_and_active_still_rejects_retired_jobs(self):
        with patch.dict(os.environ, KG_HUB_PLAN_B="active", KG_HUB_ENV_FILE="/unused"):
            env = prepared_install_env(self)
        home = Path(env["HOME"])
        config = home / ".env"
        self.assertEqual(env["KG_HUB_ENV_FILE"], str(config))
        self.assertNotIn("KG_HUB_PLAN_B", env)

        def check():
            return subprocess.run(["bash", str(INSTALL), "--check"], env=env,
                                  capture_output=True, text=True, timeout=60)

        self.assertEqual(check().returncode, 0)
        config.write_text("KG_HUB_PLAN_B=active\n")
        stale = check()
        self.assertEqual(stale.returncode, 1)
        for label in ("com.kg-hub.capsule-watch", "com.kg-hub.triage-digest"):
            self.assertIn("✗ " + label, stale.stderr)
            path = home / "Library/LaunchAgents" / (label + ".plist")
            path.rename(home / path.name)
        self.assertEqual(check().returncode, 0)

    def test_check_mode_accepts_rendered_install_and_rejects_cadence_drift(self):
        env = prepared_install_env(self)
        done = subprocess.run(["bash", str(INSTALL), "--check"],
                              capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        target = Path(env["HOME"]) / "Library/LaunchAgents/com.kg-hub.capture-probe.plist"
        doc = plistlib.loads(target.read_bytes())
        self.assertEqual(doc["StartInterval"], 120)
        target.write_text(target.read_text().replace("<integer>120</integer>", "<integer>600</integer>"))
        drift = subprocess.run(["bash", str(INSTALL), "--check"],
                               capture_output=True, text=True, timeout=60, env=env)
        self.assertNotEqual(drift.returncode, 0)
        self.assertIn("不一致", drift.stderr)

    def test_the_git_repo_placeholder_does_not_follow_whichever_checkout_ran_it(self):
        """`__GITREPO__` 必须解析成**这台机器约定的那棵工作树**，
        而不是「谁碰巧执行了安装」。

        2026-09-20 实测的坑：默认值曾是 `$REPO`（install.sh 自己在哪个检出里）。
        在主工作树里它恰好等于机器上装的那个值，所以一直没人发现。两层后果：

        1. `--check` 在任何非主工作树里必红 —— 而现在的纪律恰恰是「在独立 worktree
           上检出 origin/main、在那里跑全量再发布」。那个红与机器状态无关，
           正好淹掉它本该抓的真漂移。
        2. **更要紧**：谁要是从一个临时发布 worktree 跑过一次 install.sh，
           漂移巡检就被永久指向那个临时目录 —— 而它随后会被删掉。
           失效方式是安静的：巡检照跑、照报绿。

        这条按 linked worktree 里跑一遍来验 —— 那正是它当初漏掉的场景。
        （deploy-standard 准则 28：判断的两端要取自同一来源。）
        """
        import tempfile
        probe = Path(tempfile.mkdtemp(prefix="kg-gitrepo-probe-"))
        checkout = probe / "checkout"
        add = subprocess.run(["git", "worktree", "add", "-q", "--detach",
                              str(checkout), "HEAD"],
                             cwd=str(ROOT), capture_output=True, text=True, timeout=120)
        if add.returncode != 0:
            self.skipTest(f"建不了 worktree：{add.stderr[:120]}")
        try:
            # 要钉的属性是**不变性**，不是「等于某个具体路径」：
            # 从两个不同的检出解析，必须得到同一个答案。
            # 第一版我拿 ROOT（测试当前所在的检出）当期望值 —— 而这条测试本身就
            # 可能在 worktree 里跑，于是期望值跟着执行位置变，又犯了它要防的那个病。
            def resolve_from(path: Path) -> Path:
                done = subprocess.run(
                    ["bash", "-c",
                     'cd "$1"; git rev-parse --path-format=absolute --git-common-dir',
                     "_", str(path)],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                return Path(done.stdout.strip()).parent.resolve()

            from_here = resolve_from(ROOT)
            from_worktree = resolve_from(checkout)
            self.assertEqual(from_worktree, from_here,
                             "解析结果跟着执行位置跑了 —— 正是这条要防的")
            self.assertNotEqual(from_worktree, checkout.resolve(),
                                "解析成了临时检出本身；它随后会被删掉")
            # 真跑一遍 --check，而且跑的必须是**当前工作树里这一版**。
            #
            # `git worktree add HEAD` 取的是已提交内容，直接跑它等于测上一个版本 ——
            # 本地改了还没提交时会红，而红的原因跟被测属性无关。所以把当前的
            # deploy/ 覆盖进去再跑：这样验的是手上这份代码在 worktree 里的行为。
            shutil.rmtree(checkout / "deploy", ignore_errors=True)
            shutil.copytree(ROOT / "deploy", checkout / "deploy")
            env = prepared_install_env(self)
            done = subprocess.run(["bash", str(checkout / "deploy/mac/install.sh"),
                                   "--check"], capture_output=True, text=True, timeout=120, env=env)
            self.assertEqual(done.returncode, 0,
                             f"--check 从 worktree 跑红了：{done.stdout[-700:]}")
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(checkout)],
                           cwd=str(ROOT), capture_output=True, timeout=60)


class NonGitCheckoutTests(unittest.TestCase):
    """不是 git 检出时（最典型：从发布产物里跑）必须**出声退出**，不许猜。

    2026-09-20 实测，此前它悄悄回落到「install.sh 自己所在的目录」，于是：

        ✗ capsule-watch：缺机密（去产物目录找 .env，那儿没有）
        ✗ source-drift：机器上的与仓库里的不一致（--repo 指向了产物）

    而机器上其实什么都没错。**用一个错的值静静跑下去，比停下来糟**：
    这两条假红会长期挂着，然后淹掉它本该抓的真漂移。

    这里也没有正确的默认值可猜 —— 产物里没有任何线索指向那棵工作树。
    """

    def _artifact_copy(self) -> Path:
        """把 deploy/ 复制到一个**没有 .git** 的目录，模拟发布产物。"""
        import tempfile
        root = Path(tempfile.mkdtemp(prefix="kg-nogit-"))
        self.addCleanup(shutil.rmtree, root, True)
        shutil.copytree(ROOT / "deploy", root / "deploy")
        return root / "deploy/mac/install.sh"

    def test_it_refuses_instead_of_guessing(self):
        done = subprocess.run(["bash", str(self._artifact_copy()), "--check"],
                              capture_output=True, text=True, timeout=120)
        self.assertNotEqual(done.returncode, 0, "不是 git 检出却照样跑了下去")
        self.assertIn("不是 git 检出", done.stderr)
        self.assertIn("KG_HUB_GIT_REPO", done.stderr, "没告诉人怎么办")

    def test_an_explicit_repo_makes_it_work(self):
        """给了约定的工作树就该正常工作 —— 拒绝不能变成「从产物里根本用不了」。"""
        # **必须传约定的那棵主工作树，不是 ROOT。** ROOT 是「测试碰巧在哪个检出里」，
        # 而机器上装的 plist 指向主工作树 —— 拿 ROOT 去比，比的是两个不同的东西。
        # 同一个毛病在这个文件里今天已经是第三次（准则 28）。
        canonical = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(canonical.returncode, 0, canonical.stderr)
        env = {**prepared_install_env(self),
               "KG_HUB_GIT_REPO": str(Path(canonical.stdout.strip()).parent)}
        done = subprocess.run(["bash", str(self._artifact_copy()), "--check"],
                              capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(done.returncode, 0, done.stdout[-700:] + done.stderr[-300:])
        self.assertNotIn("✗", done.stdout)


class ManifestTests(unittest.TestCase):
    """依赖只有一份清单，Mac 的 venv 必须与它一致。

    2026-09-10 一度加过第二份 `deploy/mac/requirements.txt`，理由是「Mac 与容器
    已经漂了 5 个包」。核实后发现那 5 个是比对脚本的 bug（venv 那侧把下划线规范
    成了连字符，清单那侧没有），实际差异为零。两份内容相同的清单没有任何好处，
    只会给真正的漂移留一个藏身处，所以删掉了，改成在这里真的比一遍。
    """

    @staticmethod
    def normalise(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    def declared(self):
        out = {}
        for line in SHARED_REQUIREMENTS.read_text("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = re.match(r"([A-Za-z0-9._-]+)\s*==\s*([^\s;]+)", line)
            self.assertIsNotNone(match, f"不钉版本就不叫清单：{line}")
            out[self.normalise(match.group(1))] = match.group(2)
        return out

    def test_the_only_manifest_is_fully_pinned(self):
        self.assertTrue(self.declared())
        self.assertFalse((ROOT / "deploy" / "mac" / "requirements.txt").exists(),
                         "不要第二份清单：内容相同则无用，内容不同则是事故")

    def test_the_mac_venv_matches_the_manifest(self):
        venv = list((ROOT / "spike-graphiti" / ".venv" / "lib").glob("python*/site-packages"))
        if not venv:
            self.skipTest("这台机器上没有 kg-hub 的 venv")
        installed = {}
        for item in venv[0].iterdir():
            if item.name.endswith(".dist-info"):
                stem = item.name[: -len(".dist-info")]
                name, _, version = stem.rpartition("-")
                installed[self.normalise(name)] = version
        declared = self.declared()
        missing = sorted(k for k in declared if k not in installed)
        wrong = sorted(f"{k}: 清单 {declared[k]} / 实装 {installed[k]}"
                       for k in declared if k in installed and declared[k] != installed[k])
        self.assertEqual(missing, [], "清单里有、venv 里没装")
        self.assertEqual(wrong, [], "版本对不上")


if __name__ == "__main__":
    unittest.main()
