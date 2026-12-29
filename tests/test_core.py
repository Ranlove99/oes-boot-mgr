#!/usr/bin/env python3
"""核心逻辑单元测试（不接触真实磁盘）：python3 tests/test_core.py"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from core import bootenv, sysinfo  # noqa: E402
from core import ops  # noqa: E402

SAMPLE = """verbosity=1
bootlogo=false
console=both
fdtfile=amlogic/meson-g12b-s922x-oes-plus.dtb
kernelfile=vmlinuz-6.18.18.c944-trim
rootdev=PARTUUID=0060e0e9-02
instdisk_bootuuid="0060e0e9-01
instdisk_rootuuid="PARTUUID=0060e0e9-02
initrdfile=uInitrd-6.18.18.c944-trim
"""


class BootEnvTest(unittest.TestCase):
    def test_render_rebases_quoted_values(self):
        out = bootenv.render(SAMPLE, "abcd1234", "abcd1234",
                             "vmlinuz-new", "uInitrd-new", "amlogic/x.dtb")
        self.assertIn("rootdev=PARTUUID=abcd1234-02", out)
        self.assertIn('instdisk_bootuuid="abcd1234-01', out)   # 保留前导引号
        self.assertIn('instdisk_rootuuid="PARTUUID=abcd1234-02', out)
        self.assertIn("kernelfile=vmlinuz-new", out)
        self.assertIn("initrdfile=uInitrd-new", out)
        self.assertIn("fdtfile=amlogic/x.dtb", out)
        self.assertIn("console=both", out)  # 未涉及的键原样保留

    def test_render_appends_missing_keys(self):
        out = bootenv.render("verbosity=1\n", "deadbeef", "deadbeef", "k1", "i1", "")
        self.assertIn("rootdev=PARTUUID=deadbeef-02", out)
        self.assertIn("instdisk_bootuuid=deadbeef-01", out)
        self.assertIn("kernelfile=k1", out)
        self.assertNotIn("fdtfile=", out)

    def test_render_keeps_partuuid_prefix_style(self):
        src = "rootdev=0060e0e9-02\ninstdisk_rootuuid=0060e0e9-02\n"
        out = bootenv.render(src, "11112222", "11112222")
        self.assertIn("rootdev=11112222-02", out)  # 不带 PARTUUID= 时也保持一致

    def test_filenames_strips_quotes(self):
        names = bootenv.filenames(SAMPLE)
        self.assertEqual(names["kernelfile"], "vmlinuz-6.18.18.c944-trim")
        self.assertEqual(names["initrdfile"], "uInitrd-6.18.18.c944-trim")

    def test_env_root_base(self):
        self.assertEqual(bootenv.env_root_base(SAMPLE), "0060e0e9")


def make_info(loader_kernel="vmlinuz-old", boot_kernel="vmlinuz-new", lock="ssd",
              root_on_emmc=False, installed=True, enabled=True,
              boot_part="/dev/mmcblk1p1"):
    info = {
        "chain": {
            "root_dev": "/dev/sda2", "root_partuuid": "aabbccdd-02", "root_base": "aabbccdd",
            "root_disk": "sda", "root_on_emmc": root_on_emmc, "boot_dir": "/boot",
            "boot_part": boot_part, "boot_base": "aabbccdd", "ubootpart": "/dev/mmcblk1p1",
            "loader_part": "/dev/mmcblk1p1", "loader_base": "11223344", "loader_avail_kb": 200000,
            "cmdline": "root=PARTUUID=aabbccdd-02 ubootpart=/dev/mmcblk1p1",
            "boot_env": "kernelfile=%s\n" % boot_kernel,
            "boot_env_files": {"kernelfile": boot_kernel, "initrdfile": "", "fdtfile": "",
                               "rootdev": "PARTUUID=aabbccdd-02"},
            "loader_env": "kernelfile=%s\n" % loader_kernel,
            "loader_env_kernel": loader_kernel, "loader_env_root": "PARTUUID=aabbccdd-02",
            "loader_files": [],
        },
        "guard": {"installed": installed, "enabled": enabled, "lock": lock,
                  "auto_repair": True, "auto_reboot": False, "last_sync": {}, "log_tail": []},
        "disks": [],
        "support": {},
    }
    info["support"] = sysinfo.support_of(info)
    info["issues"] = sysinfo.analyze(info)
    return info


class AnalyzeTest(unittest.TestCase):
    def codes(self, info):
        return [i["code"] for i in info["issues"]]

    def test_healthy(self):
        self.assertIn("healthy", self.codes(make_info("k", "k")))

    def test_kernel_desync(self):
        self.assertIn("kernel-desync", self.codes(make_info()))

    def test_guard_missing(self):
        self.assertIn("no-guard", self.codes(make_info("k", "k", installed=False)))

    def test_emmc_fallback(self):
        self.assertIn("emmc-fallback", self.codes(make_info("k", "k", root_on_emmc=True)))

    def test_unsupported(self):
        info = make_info("k", "k")
        info["chain"]["loader_part"] = ""
        info["chain"]["boot_env"] = ""
        info["chain"]["root_base"] = ""
        info["support"] = sysinfo.support_of(info)
        info["issues"] = sysinfo.analyze(info)
        self.assertIn("unsupported", self.codes(info))


class FstabTest(unittest.TestCase):
    def test_rewrite(self):
        src = ("# comment\n"
               "/dev/mmcblk1p2\t/\tbtrfs\tdefaults\t0 0\n"
               "/dev/mmcblk1p1\t/boot\tvfat\tdefaults\t0 2\n"
               "/dev/sdb1\t/vol1\tbtrfs\tdefaults\t0 0\n")
        with tempfile.NamedTemporaryFile("w", suffix=".fstab", delete=False) as fh:
            fh.write(src)
            path = fh.name
        try:
            ops._rewrite_fstab(path, "newboot-01", "newroot-02")
            with open(path) as fh:
                text = fh.read()
            self.assertIn("PARTUUID=newroot-02\t/\tbtrfs", text)
            self.assertIn("PARTUUID=newboot-01\t/boot\tvfat", text)
            self.assertIn("/vol1", text)
            self.assertIn("# comment", text)
        finally:
            os.unlink(path)


class TargetPickTest(unittest.TestCase):
    def test_boot_part_detection(self):
        disk = {"partitions": [
            {"path": "/dev/sda1", "role": "boot", "fstype": "vfat", "partuuid": "x-01"},
            {"path": "/dev/sda2", "role": "fnos-root", "fstype": "btrfs", "partuuid": "x-02"},
        ]}
        self.assertEqual(ops._boot_part_of(disk), "/dev/sda1")

    def test_boot_part_fallback_vfat(self):
        disk = {"partitions": [
            {"path": "/dev/nvme0n1p1", "role": "unknown", "fstype": "vfat", "partuuid": "y-01"},
        ]}
        self.assertEqual(ops._boot_part_of(disk), "/dev/nvme0n1p1")


class UpgradeReadyTest(unittest.TestCase):
    """升级就绪判定：只有"内核/rootdev 对不上"才该拦下升级。"""

    def up(self, loader_kernel="k", loader_root="PARTUUID=aabbccdd-02",
           loader_fdt="", boot_fdt="", avail=200000):
        info = make_info(loader_kernel, "k")
        info["chain"]["loader_env_root"] = loader_root
        info["chain"]["loader_avail_kb"] = avail
        info["chain"]["boot_env_files"]["fdtfile"] = boot_fdt
        return sysinfo.upgrade_status(info, {"fdtfile": loader_fdt}, {})

    def test_same_kernel_is_ready(self):
        up = self.up()
        self.assertTrue(up["ready"])
        # 测试环境没有 systemd 单元，preboot 会是 warn；它是兜底项，不拦升级
        self.assertIn(up["verdict"], ("safe", "warn"))
        self.assertTrue(all(c["ok"] for c in up["checks"] if c["level"] == "error"))

    def test_kernel_desync_blocks(self):
        info = make_info("vmlinuz-old", "vmlinuz-new")
        up = sysinfo.upgrade_status(info, {}, {})
        self.assertFalse(up["ready"])
        self.assertEqual(up["verdict"], "block")
        bad = [c["key"] for c in up["checks"] if not c["ok"]]
        self.assertIn("kernel", bad)

    def test_rootdev_mismatch_blocks(self):
        up = self.up(loader_root="PARTUUID=ffffffff-02")
        self.assertFalse(up["ready"])
        self.assertIn("rootdev", [c["key"] for c in up["checks"] if not c["ok"]])

    def test_fdt_and_space_are_soft(self):
        up = self.up(loader_fdt="a.dtb", boot_fdt="b.dtb", avail=50 * 1024)
        self.assertTrue(up["ready"])          # 软项不拦升级
        self.assertEqual(up["verdict"], "warn")
        self.assertIn("fdt", [c["key"] for c in up["checks"] if not c["ok"]])

    def test_layout_mismatch_warns_but_not_block(self):
        """u-boot 读 eMMC、/boot 却挂 SSD：这是隐患，但不该挡住启动守护。

        1.1.15 之前它是 error 级 → verdict=block → 前端"启动升级守护"被拒，
        而"一键修复"又不处理布局，用户就卡在死循环里。布局不会让装包当场失败
        （真正会让装包失败的是 dpkg 配置坏掉），所以降为 warn。
        """
        info = make_info("k", "k", boot_part="/dev/sda1")
        up = sysinfo.upgrade_status(info, {}, {})
        self.assertTrue(up["ready"])                      # 可以启动守护
        self.assertEqual(up["verdict"], "warn")
        self.assertIn("layout", [c["key"] for c in up["checks"] if not c["ok"]])
        self.assertIn("引导布局", up["headline"])
        lay = [c for c in up["checks"] if c["key"] == "layout"][0]
        self.assertEqual(lay["level"], "warn")
        self.assertEqual(lay["fix"], "hybrid")            # 仍给出一键修复入口

    def test_layout_ok_when_boot_on_loader(self):
        info = make_info("k", "k", boot_part="/dev/mmcblk1p1")
        up = sysinfo.upgrade_status(info, {}, {})
        self.assertTrue([c for c in up["checks"] if c["key"] == "layout"][0]["ok"])

    def test_last_shutdown_matched(self):
        info = make_info("k", "k")
        up = sysinfo.upgrade_status(info, {}, {"time": "2026-11-07 00:40:00",
                                               "kernelfile": "k", "reason": "shutdown"})
        self.assertTrue(up["last_shutdown"]["synced"])
        self.assertTrue(up["last_shutdown"]["matches"])

    def test_dpkg_cfg_broken_blocks_everything(self):
        """dpkg 读不了配置文件时，任何装包都会秒失败——必须压过其他所有项。"""
        from core import guard
        orig = guard.dpkg_cfg_problem
        guard.dpkg_cfg_problem = lambda: (
            True,
            "dpkg: error: configuration error: /etc/dpkg/dpkg.cfg.d/99oesboot-sync:1: "
            "unbalanced quotes in 'post-invoke'",
            "/etc/dpkg/dpkg.cfg.d/99oesboot-sync",
        )
        try:
            info = make_info("k", "k", boot_part="/dev/sda1")  # 布局也不对
            up = sysinfo.upgrade_status(info, {}, {})
            self.assertEqual(up["verdict"], "block")
            self.assertFalse(up["ready"])
            self.assertIn("dpkg", up["headline"])          # dpkg 优先于布局
            bad = [c["key"] for c in up["checks"] if not c["ok"]]
            self.assertIn("dpkgcfg", bad)
        finally:
            guard.dpkg_cfg_problem = orig

    def test_dpkg_hook_is_quote_free(self):
        """post-invoke 一旦带引号就可能被 dpkg 判成不配平，整机包管理瘫痪。"""
        from core import guard
        self.assertNotIn('"', guard.DPKG_HOOK)
        self.assertNotIn("'", guard.DPKG_HOOK)
        self.assertNotIn(">", guard.DPKG_HOOK)
        self.assertNotIn("|", guard.DPKG_HOOK)
        self.assertIn("post-invoke /usr/local/sbin/oesboot-dpkg-hook", guard.DPKG_HOOK)


class OtaResultTest(unittest.TestCase):
    """结算结果：年龄、忽略标记、证据字段。

    这台机器上真实存在一条 11-26 的失败结算（fail_pkg=trim）。
    如果界面把它当"现在失败了"来渲染，或者没法收起来，用户每天都要
    面对一张 6 天前的红卡——所以 age / dismissed 必须准确。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="oesboot-ota-")
        self._orig = (sysinfo.OTA_LAST, sysinfo.OTA_REPORT, sysinfo.OTA_DISMISS)
        sysinfo.OTA_LAST = os.path.join(self.tmp, "ota-last.txt")
        sysinfo.OTA_REPORT = os.path.join(self.tmp, "ota-report.txt")
        sysinfo.OTA_DISMISS = os.path.join(self.tmp, "ota-dismissed.txt")

    def tearDown(self):
        (sysinfo.OTA_LAST, sysinfo.OTA_REPORT, sysinfo.OTA_DISMISS) = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, path, **kv):
        with open(path, "w") as fh:
            for k, v in kv.items():
                fh.write("%s=%s\n" % (k, v))

    def test_missing_file_gives_safe_defaults(self):
        r = sysinfo._ota_result()
        self.assertEqual(r["state"], "")
        self.assertEqual(r["age"], -1)
        self.assertFalse(r["dismissed"])

    def test_age_counts_from_finished(self):
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 6 * 86400))
        self._write(sysinfo.OTA_LAST, since="2026-11-26 13:08:29",
                    finished=old, state="failed", evidence="1",
                    fail_pkg="trim", fail_line="failed to update 'trim'")
        r = sysinfo._ota_result()
        self.assertEqual(r["state"], "failed")
        self.assertEqual(r["fail_pkg"], "trim")
        self.assertAlmostEqual(r["age"], 6 * 86400, delta=120)

    def test_dismiss_only_matches_same_round(self):
        self._write(sysinfo.OTA_LAST, since="2026-11-26 13:08:29",
                    finished="2026-11-26 13:18:29", state="failed", evidence="1",
                    fail_pkg="trim", fail_line="failed to update 'trim'")
        self.assertFalse(sysinfo._ota_result()["dismissed"])
        # 上一轮的忽略标记不能顺带把这一轮也吞掉
        self._write(sysinfo.OTA_DISMISS, since="2026-11-20 09:00:00")
        self.assertFalse(sysinfo._ota_result()["dismissed"])
        self._write(sysinfo.OTA_DISMISS, since="2026-11-26 13:08:29")
        r = sysinfo._ota_result()
        self.assertTrue(r["dismissed"])
        # 忽略只影响展示，证据一个字都不能丢
        self.assertEqual(r["fail_line"], "failed to update 'trim'")
        self.assertEqual(r["fail_pkg"], "trim")


class SyncScriptTest(unittest.TestCase):
    """守护脚本的结算判定：没有装包报错就不能算"升级失败"。"""

    def _text(self):
        path = os.path.join(ROOT, "app", "assets", "oes-boot-sync.sh")
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_finalize_records_evidence(self):
        text = self._text()
        self.assertIn("evidence=${_evidence:-0}", text)

    def test_no_evidence_means_no_bundle(self):
        # 开了守护又取消、或只跑了 apt update，都不该留下几百 KB 现场，
        # 更不该在首屏挂一张"升级失败"的红卡。
        text = self._text()
        self.assertIn('if [ "${_evidence:-0}" = "1" ]; then', text)
        self.assertIn("dpkg: error processing", text)

    def test_trace_fallback_filters_by_window(self):
        """ota-trace.log 是累积文件：退回它找证据时必须按本轮 since 过滤时间戳。

        12-25 的误判就是把 11-19 13:44:35 的 `failed to update 'trim'`
        算成当轮失败证据，凭空刷出一张红卡。
        """
        text = self._text()
        self.assertIn('_since_iso=$(printf \'%s\' "${_bs:-}" | tr \' \' \'T\')', text)
        m = re.search(r"""awk -v since="\$_since_iso" '([^']+)' "\$OTA_TRACE\"""", text)
        self.assertIsNotNone(m, "未找到带时间窗过滤的 awk 回溯")
        sample = "\n".join([
            "2026-11-19T13:44:35+0800 OES trim-update[1]: failed to update 'trim'.",
            "2026-12-25T12:20:11+0800 OES trim-update[2]: failed to install 'trim'.",
        ]) + "\n"
        out = subprocess.run(["awk", "-v", "since=2026-12-25T09:35:57", m.group(1)],
                             input=sample, text=True, capture_output=True, check=True).stdout
        self.assertIn("2026-12-25T12:20:11", out)
        self.assertNotIn("2026-11-19", out)
        lines = subprocess.run(["grep", "-oE", "failed to (install|update) '[^']+'"],
                               input=out, text=True, capture_output=True, check=True).stdout
        self.assertEqual(lines.strip(), "failed to install 'trim'")

    def test_no_evidence_downgrades_state(self):
        """v1.1.21 嘴上说「不算升级失败」，却留着 state=failed，界面照挂红卡。"""
        text = self._text()
        block = text.split('if [ "$_evidence" = "0" ]; then', 1)[1].split("\n        fi", 1)[0]
        self.assertIn('_state="idle"', block)

    def test_favicon_never_404s(self):
        path = os.path.join(ROOT, "app", "server.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('if safe == "favicon.ico"', text)
        self.assertIn("204", text)

    def test_yields_survive_reboot(self):
        """让路计数只在 /run（tmpfs）里，重启就没了——必须落一份到持久目录。

        12-02 实测：窗口里显示「已让路 12 次」，重启后结算记 yields=0。
        """
        text = self._text()
        self.assertGreaterEqual(text.count("ota-yields.txt"), 3)   # 写入 + tmp + 读取

    def test_proc_cmdline_read_is_quiet(self):
        """`tr < /proc/<pid>/cmdline` 的重定向失败由 shell 报错，2>/dev/null 拦不住。"""
        text = self._text()
        self.assertIn('cat "$_p/cmdline" 2>/dev/null', text)
        self.assertNotIn("""tr '\\0' ' ' < "$_p/cmdline\"""", text)

    def test_zombie_dpkg_does_not_trigger_yield(self):
        """12-29：server.py 遗留的 [dpkg] <defunct> 被当成升级在跑，误让路 191 次。

        真实执行守护脚本里的 ota_busy()，把 /proc 换成临时目录：
        Z 态 dpkg 必须忽略，S 态活着的 dpkg 仍要触发让路。
        """
        text = self._text()
        start = text.index("ota_busy() {")
        end = text.index("\n}\n", start) + 3
        func = text[start:end].replace("/proc/[0-9]*", "$FAKE_PROC/[0-9]*")
        script = ('OTA_YIELD=1\nFAKE_PROC="$1"\n' + func +
                  '\nota_busy; echo "BUSY=$? PID=${OTA_PID:-}"\n')

        def fake_proc(pid, comm, state):
            d = os.path.join(tmp, pid)
            os.mkdir(d)
            with open(os.path.join(d, "comm"), "w", encoding="utf-8") as fh:
                fh.write(comm + "\n")
            with open(os.path.join(d, "stat"), "w", encoding="utf-8") as fh:
                fh.write("%s (%s) %s 1 1 1\n" % (pid, comm, state))

        with tempfile.TemporaryDirectory() as tmp:
            fake_proc("111", "dpkg", "Z")       # 12-28 遗留的僵尸
            fake_proc("222", "systemd", "S")    # 无关进程
            out = subprocess.run(["bash", "-c", script, "_", tmp],
                                 text=True, capture_output=True, check=True).stdout
            self.assertIn("BUSY=1", out)
            fake_proc("333", "dpkg", "S")       # 真正在装包
            out = subprocess.run(["bash", "-c", script, "_", tmp],
                                 text=True, capture_output=True, check=True).stdout
            self.assertIn("BUSY=0 PID=333", out)

    def test_timeout_reaps_killed_child(self):
        """util.run() 超时 kill 后必须 reap，否则常驻服务会积攒僵尸 dpkg。"""
        path = os.path.join(ROOT, "app", "core", "util.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        block = text.split("except subprocess.TimeoutExpired:", 1)[1].split("out, err, rc =", 1)[0]
        self.assertIn("proc.kill()", block)
        self.assertIn("proc.communicate(", block)

    def test_server_reaps_stale_zombies(self):
        """server.py 必须能清掉老版本已经留下的僵尸，且只收自己的 Z 态残骸。"""
        path = os.path.join(ROOT, "app", "server.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("os.waitpid(int(name), os.WNOHANG)", text)
        self.assertIn('state != "Z" or ppid != me', text)


if __name__ == "__main__":
    unittest.main(verbosity=2)