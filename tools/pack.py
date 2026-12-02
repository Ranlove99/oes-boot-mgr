#!/usr/bin/env python3
"""不依赖 fnpack 的 fpk 打包器（纯 Python，可在 macOS / 任意平台运行）。

fnpack 只发布 linux-amd64 二进制，在 macOS 或 ARM 机器上根本跑不起来，
于是"改完代码想装到设备上验证"这件事就断了。fpk 本身只是一个 gzip 压缩的
tar 包（manifest + app.tgz + cmd/ + config/ + 图标），checksum 是 app.tgz 的
md5，写进 manifest 的 checksum 字段——照这个结构打出来的包 fnOS 能直接装。

用法：
    python3 tools/pack.py            # 产物 dist/oesboot_<ver>_<platform>.fpk
    python3 tools/pack.py --verify   # 打完顺带校验结构与 checksum
"""
import hashlib
import io
import os
import sys
import tarfile
from gzip import GzipFile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
DIST = os.path.join(ROOT, "dist")

# 固定时间戳，保证同样的源码打出同样的包（gzip 头 1f8b0808 00000000 02ff）
MTIME = 0
SKIP_NAMES = {".DS_Store", "app.sock"}
SKIP_DIRS = {"__pycache__", ".git", ".pytest_cache"}


def _manifest_kv(key):
    with open(os.path.join(ROOT, "manifest"), encoding="utf-8") as fh:
        for line in fh:
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    return ""


def _walk(base, arc_prefix=""):
    """按稳定顺序列出 (arcname, diskpath)，目录项也一并列出。

    fnOS 安装器依赖 tar 里的目录项识别结构，只写文件不写目录会装不上。
    """
    out = []
    for name in sorted(os.listdir(base)):
        full = os.path.join(base, name)
        if name in SKIP_NAMES:
            continue
        if os.path.isdir(full):
            if name in SKIP_DIRS:
                continue
            arc = (arc_prefix + "/" + name).lstrip("/")
            out.append((arc + "/", full))
            out.extend(_walk(full, arc))
        elif name.endswith(".pyc"):
            continue
        else:
            out.append(((arc_prefix + "/" + name).lstrip("/"), full))
    return out


def _tar_gz(files, gzip_name):
    buf = io.BytesIO()
    with GzipFile(fileobj=buf, mode="wb", mtime=MTIME, compresslevel=9,
                  filename=gzip_name) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tf:
            for arcname, diskpath in files:
                ti = tf.gettarinfo(diskpath, arcname=arcname)
                ti.mtime = MTIME
                ti.uid = ti.gid = 0
                ti.uname = ti.gname = ""
                if ti.isdir():
                    ti.mode = 0o755
                    tf.addfile(ti)
                elif ti.isfile():
                    # 脚本必须保留可执行位，否则装到设备上起不来
                    head = b""
                    with open(diskpath, "rb") as fh:
                        head = fh.read(2)
                    ti.mode = 0o755 if head == b"#!" or arcname.startswith("bin/") else 0o644
                    with open(diskpath, "rb") as fh:
                        tf.addfile(ti, fh)
    return buf.getvalue()


def build():
    version = _manifest_kv("version")
    appname = _manifest_kv("appname")
    platform = _manifest_kv("platform") or "arm"
    os.makedirs(DIST, exist_ok=True)
    print("==> %s %s (%s)" % (appname, version, platform))

    app_tgz = _tar_gz(_walk(APP), "app.tgz")
    checksum = hashlib.md5(app_tgz).hexdigest()
    print("  app.tgz: %d 字节, md5=%s" % (len(app_tgz), checksum))

    with open(os.path.join(ROOT, "manifest"), encoding="utf-8") as fh:
        manifest = fh.read().rstrip("\n")
    manifest += "\nchecksum = %s\n" % checksum
    mf_tmp = os.path.join(DIST, ".manifest.%s" % platform)
    with open(mf_tmp, "w", encoding="utf-8") as fh:
        fh.write(manifest)

    app_tgz_tmp = os.path.join(DIST, ".app.tgz.%s" % platform)
    with open(app_tgz_tmp, "wb") as fh:
        fh.write(app_tgz)

    files = [("manifest", mf_tmp)]
    for sub in ("cmd", "config", "wizard"):
        base = os.path.join(ROOT, sub)
        if os.path.isdir(base):
            files.extend(_walk(base, sub))
    for icon in ("ICON.PNG", "ICON_256.PNG"):
        path = os.path.join(ROOT, icon)
        if os.path.isfile(path):
            files.append((icon, path))
    files.append(("app.tgz", app_tgz_tmp))

    fpk_bytes = _tar_gz(files, "%s.fpk" % appname)
    name = "%s_%s_%s.fpk" % (appname, version, platform)
    path = os.path.join(DIST, name)
    with open(path, "wb") as fh:
        fh.write(fpk_bytes)

    for tmp in (mf_tmp, app_tgz_tmp):
        try:
            os.unlink(tmp)
        except OSError:
            pass

    sha = hashlib.sha256(fpk_bytes).hexdigest()
    print("  %s: %d 字节" % (name, len(fpk_bytes)))
    print("  sha256: %s" % sha)
    with open(os.path.join(DIST, "%s_%s.sha256" % (appname, version)), "w") as fh:
        fh.write("%s  %s\n" % (sha, name))
    return path


def verify(path):
    """校验结构与 checksum：装不上的包不值得上传。"""
    print("==> 校验 %s" % os.path.basename(path))
    with open(path, "rb") as fh:
        head = fh.read(4)
    assert head[:2] == b"\x1f\x8b", "不是 gzip"
    with tarfile.open(path, "r:gz") as tf:
        names = tf.getnames()
        for must in ("manifest", "app.tgz", "cmd/main", "cmd/install_init",
                     "cmd/install_callback", "config/privilege", "config/resource",
                     "ICON.PNG", "ICON_256.PNG"):
            assert must in names, "缺少 %s" % must
        declared = ""
        for line in tf.extractfile("manifest").read().decode("utf-8").splitlines():
            if line.startswith("checksum"):
                declared = line.split("=", 1)[1].strip()
        actual = hashlib.md5(tf.extractfile("app.tgz").read()).hexdigest()
        assert declared == actual, "checksum 不符: %s != %s" % (declared, actual)
        # app.tgz 里必须真的带着 server.py，否则装完点开是白屏
        with tarfile.open(fileobj=io.BytesIO(tf.extractfile("app.tgz").read()), mode="r:gz") as inner:
            inner_names = inner.getnames()
            for must in ("server.py", "cli.py", "core/sysinfo.py", "ui/index.html",
                         "assets/oes-boot-sync.sh"):
                assert must in inner_names, "app.tgz 缺少 %s" % must
    print("  结构 / checksum / app.tgz 内容 全部通过")
    return True


if __name__ == "__main__":
    fpk = build()
    if "--verify" in sys.argv:
        verify(fpk)
