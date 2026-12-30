"""Read-only, Python 3.6 compatible VPS check. Only timing and fixed states leave the host."""
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import time


def require(condition):
    if not condition:
        raise ValueError("inconsistent push state")


def digest(data):
    return hashlib.sha256(data).hexdigest().encode("ascii")


def read_tab():
    return subprocess.check_output(["/usr/bin/crontab", "-l"], timeout=4,
                                   stderr=subprocess.DEVNULL)


def writer_idle(path):
    # Never take the producer's lock or create one if it is missing.
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid())
    key = "%02x:%02x:%d" % (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
    return not any(key in row.split() for row in Path("/proc/locks").read_text().splitlines())


def read_file(path, limit, private=False):
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1)
        if private:
            require(stat.S_IMODE(info.st_mode) == 0o600)
        data = stream.read(limit + 1)
        require(0 < len(data) <= limit and len(data) == info.st_size)
        return data


def verify(home, archive, log):
    # This establishes local consistency only. The release record stays independent.
    info = archive.lstat()
    require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.getuid())
    require({p.name for p in archive.iterdir()} ==
            {"batch", "before", "receipt", "writer", "watermark", "log.sha256"})

    def saved(name, size):
        return read_file(archive / name, size, private=True)

    root = archive.parent
    require(writer_idle(root / ".lock"))
    batch = saved("batch", 16)
    require(re.fullmatch(b"[0-9a-f]{16}", batch))
    current = read_tab()
    require(saved("receipt", 82) == batch + b" " + digest(current) + b"\n")
    before = saved("before", 262144).splitlines(True)
    after = current.splitlines(True)
    require(len(before) == len(after))
    (i,) = [index for index, row in enumerate(before) if row != after[index]]
    require(before[i].startswith(b"*/30 * * * * ") and b"kg-push-capsules.py" in before[i])
    tag = archive.name[len("retired-"):].encode("ascii")
    require(re.fullmatch(br"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*", tag))
    require(after[i].endswith(before[i]))
    prefix = after[i][:-len(before[i])]
    match = re.fullmatch(br"# ([A-Za-z0-9-]+) kg-hub hold ", prefix)
    require(match and match.group(1).lower().replace(b"-", b"") == tag.lower().replace(b"-", b""))
    for row in after:
        if not row.lstrip().startswith(b"#"):
            require(b"kg-push-capsules" not in row and b"vps_push_capsules" not in row)
    require(saved("writer", 262144) == read_file(home / "clawd/scripts/kg-push-capsules.py", 262144))
    require(saved("watermark", 4194304) == read_file(root / "state.json", 4194304))
    require(saved("log.sha256", 64) == digest(log))
    require(log.endswith(b"\n") and re.search(br"\[done\] pushed=0 state_entries=\d+$", log.splitlines()[-1]))
    require(writer_idle(root / ".lock") and read_tab() == current)


def report(home):
    root = home / ".kg-hub-push"
    path = root / "push.log"
    rows = [str(int(time.time())), "0", "unavailable"]
    archives = None
    try:
        if not root.exists() and not root.is_symlink():
            return "\n".join(rows)
        require(not root.is_symlink())
        archives = [p for p in root.iterdir() if p.name.startswith("retired-")]
        if not archives and not path.exists():
            return "\n".join(rows)
        stamp = path.lstat()
        rows[1] = str(int(stamp.st_mtime))
        log = read_file(path, 6291456)
        failure = re.search(br"\[raw\] (?:stopped|unconfirmed)\b", log.splitlines()[-1])
        rows[2] = failure.group().decode("ascii") if failure else "ok"
        if archives:
            (archive,) = archives
            verify(home, archive, log)
            latest = path.lstat()
            require(os.path.samestat(stamp, latest) and stamp.st_mtime_ns == latest.st_mtime_ns)
            rows.append("KG_PUSH_RETIREMENT=verified")
    except (OSError, ValueError, subprocess.SubprocessError):
        if archives != []:
            rows.append("KG_PUSH_RETIREMENT=drift")
        else:
            rows[1] = "0"
    return "\n".join(rows)


if __name__ == "__main__":
    print(report(Path.home()))
