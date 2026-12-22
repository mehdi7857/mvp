#!/usr/bin/env python3
"""Turn programs that were started by hand on the Ubuntu server into services that come back
after a crash or a reboot. Only the names in TARGETS are touched.

  sudo python3 server_autostart.py plan      show what would be done; changes nothing
  sudo python3 server_autostart.py install   do it, one program at a time
  sudo python3 server_autostart.py status
  sudo python3 server_autostart.py remove    stop these services and delete them

Folder, command, log file and settings are copied from the running program. The paper bots are
forced to stay paper. Wallet keys found in a program's environment are never copied.
"""
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

PAPER = {"ENABLE_LIVE": "0", "PA_ENABLE_LIVE": "0"}
# service name: (how to recognise the command, is it a paper trading bot, start after)
TARGETS = {
    "funding-paper": (lambda a: a[-2:] == ["-m", "src.main"], True, ""),
    "price-paper": (lambda a: a[-2:] == ["-m", "src.price_action_bot"], True, ""),
    "vector-paper": (lambda a: a[-2:] == ["-m", "run_live_runner_dev"], True, ""),
    "qwen-chat": (lambda a: len(a) > 1 and a[-1].endswith("/qwen-chat-client/rtl_chat.py"), False, "vllm.service"),
}
UNITS = Path("/etc/systemd/system")
SETTINGS = Path("/etc/server-autostart")
SESSION = re.compile(r"^(SSH_|XDG_|DBUS_|LC_|LESS|LS_|GPG_|GNOME_|GTK_|QT_|SUDO_|VSCODE_|TERM|COLORTERM$|DISPLAY$|WAYLAND"
                     r"|PWD$|OLDPWD$|SHLVL$|_$|MAIL$|USER$|LOGNAME$|SHELL$|HOME$|PS1$|INVOCATION_ID$|JOURNAL_STREAM$|MANAGERPID)")
WALLET = re.compile(r"PRIVATE|SEED|MNEMONIC|WALLET|^HL_|^HYPERLIQUID_", re.I)
SECRET = re.compile(r"KEY|SECRET|TOKEN|PASSW|PRIVATE|SEED|MNEMONIC", re.I)
OFF = {"", "0", "false", "no", "off"}


def sh(*args):
    return subprocess.run(args, capture_output=True, text=True)


def systemctl(*args):
    return sh("systemctl", *args).stdout.strip()


def argv(pid):
    try:
        return [a for a in Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0") if a]
    except OSError:
        return []


def pids():
    return [int(p) for p in os.listdir("/proc") if p.isdigit()]


def matching(name):
    return [p for p in pids() if TARGETS[name][0](argv(p))]


def service_of(pid):
    try:
        group = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return ""
    found = re.search(r"/system\.slice/(?:.*/)?([^/\n]+\.service)", group)
    return found.group(1) if found else ""


def log_target(pid, fd):
    try:
        path = os.readlink(f"/proc/{pid}/fd/{fd}")
        if os.path.isfile(path) and not re.search(r"\s", path):
            return f"append:{path}"
    except OSError:
        pass
    return "journal"


def read(name, pid):
    """Everything needed to start the same program again. Raises ValueError if it is not safe."""
    args = argv(pid)
    env = dict(item.split("=", 1) for item in
               Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace").split("\0") if "=" in item)
    cwd = os.readlink(f"/proc/{pid}/cwd")
    if not os.path.isdir(cwd):
        raise ValueError(f"its folder no longer exists: {cwd}")
    program = args[0] if args[0].startswith("/") else shutil.which(args[0], path=env.get("PATH"))
    if not program or not os.path.exists(program):
        raise ValueError(f"cannot find the program {args[0]}")
    if TARGETS[name][1]:
        live = [k for k in PAPER if env.get(k, "").strip().lower() not in OFF]
        config = Path(env.get("CONFIG_PATH", "config.yaml"))
        config = config if config.is_absolute() else Path(cwd) / config
        if config.is_file():
            live += [f"{config.name}: {m[0].strip()}" for m in
                     re.finditer(r"(?m)^\s*(?:PA_)?ENABLE_LIVE\s*:\s*([^#\s]*)", config.read_text(errors="replace"))
                     if m[1].strip("'\"").lower() not in OFF]
        if live:
            raise ValueError(f"LIVE trading is switched on ({', '.join(live)}); not touched")
    keep, left_out = {}, []
    for key, value in env.items():
        if SESSION.match(key) or key in PAPER:
            continue
        if WALLET.search(key) or "\n" in value:
            left_out.append(key)
        else:
            keep[key] = value
    if TARGETS[name][1]:
        keep.update(PAPER)
    user = pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid)
    return dict(args=[program, *args[1:]], cwd=cwd, env=keep, left_out=left_out, user=user,
                out=log_target(pid, 1), err=log_target(pid, 2))


def quote(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def unit_text(name, p):
    after = TARGETS[name][2]
    return f"""[Unit]
Description={name} (made by server_autostart.py)
Wants=network-online.target
After=network-online.target {after}
StartLimitIntervalSec=0

[Service]
User={p['user'].pw_name}
WorkingDirectory={p['cwd'].replace('%', '%%')}
Environment=HOME={p['user'].pw_dir}
EnvironmentFile={SETTINGS / (name + '.env')}
ExecStart={' '.join(quote(a) for a in p['args'])}
Restart=always
RestartSec=15
StandardOutput={p['out'].replace('%', '%%')}
StandardError={p['err'].replace('%', '%%')}
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
"""


def env_text(env):
    esc = lambda v: re.sub(r'([\\"`$])', r"\\\1", v)
    return "".join(f'{k}="{esc(v)}"\n' for k, v in sorted(env.items()))


def write_private(path, text):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def describe(name):
    """('ready', pid, details) or (state, None, text)."""
    found = matching(name)
    if (UNITS / f"{name}.service").exists():
        extra = [p for p in found if service_of(p) != f"{name}.service"]
        return "done", None, f"already a service; WARNING: also started by hand (pid {extra})" if extra else "already a service"
    if not found:
        return "absent", None, "not running, so there is nothing to copy; start it once by hand, then run this again"
    if len(found) > 1:
        return "blocked", None, f"runs {len(found)} times (pids {found}); keep one, then run this again"
    if service_of(found[0]):
        return "done", None, f"already managed by {service_of(found[0])}"
    try:
        return "ready", found[0], read(name, found[0])
    except (ValueError, OSError) as exc:
        return "blocked", None, str(exc)


def plan():
    for name in TARGETS:
        state, pid, info = describe(name)
        if state != "ready":
            print(f"{name}: {info}")
            continue
        print(f"{name}: pid {pid} -> service | folder {info['cwd']} | user {info['user'].pw_name} | log {info['out']}")
        print(f"    settings copied: {', '.join(sorted(info['env']))}")
        if info["left_out"]:
            print(f"    NOT copied: {', '.join(info['left_out'])}")
    others()


def others():
    """Long-running Python jobs outside TARGETS: who starts them?"""
    print("--- other jobs (not touched)")
    for pid in pids():
        line = " ".join(argv(pid))
        if "qwen3-training" not in line or pid == os.getpid():
            continue
        chain, p = [], pid
        for _ in range(8):
            try:
                p = int(re.search(r"(?m)^PPid:\s*(\d+)", Path(f"/proc/{p}/status").read_text())[1])
            except (OSError, TypeError):
                break
            if p <= 1:
                break
            chain.append(os.path.basename((argv(p) or ["?"])[0]) + f"({p})")
        print(f"{pid}: {line[:110]}\n    service: {service_of(pid) or 'none'} | started by: {' < '.join(chain) or 'init'}")


def alive(pid):
    return bool(argv(pid))


def adopt(name, pid, p):
    unit = UNITS / f"{name}.service"
    write_private(SETTINGS / f"{name}.env", env_text(p["env"]))
    unit.write_text(unit_text(name, p))
    check = sh("systemd-analyze", "verify", str(unit))
    if check.returncode:
        unit.unlink()
        return f"FAIL: the service file is not valid, nothing was changed: {check.stderr.strip()[-300:]}"
    systemctl("daemon-reload")
    os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        if not alive(pid):
            break
        time.sleep(1)
    else:
        unit.unlink()
        systemctl("daemon-reload")
        return "FAIL: the old program did not stop; it keeps running as before"
    time.sleep(3)
    if matching(name):
        unit.unlink()
        systemctl("daemon-reload")
        return "FAIL: something else starts this program again by itself; left as it was"
    systemctl("enable", name)
    systemctl("start", name)
    time.sleep(12)
    if systemctl("is-active", name) != "active" or systemctl("show", "-p", "NRestarts", "--value", name) != "0":
        tail = sh("journalctl", "-u", name, "-n", "8", "-o", "cat").stdout
        return f"FAIL: the service does not stay up; it keeps retrying every 15 seconds\n{tail}"
    return "OK: running as a service, comes back after a crash or reboot"


def install():
    failed = False
    for name in TARGETS:
        state, pid, info = describe(name)
        print(f"{name}: ", end="", flush=True)
        result = adopt(name, pid, info) if state == "ready" else info
        failed = failed or state == "blocked" or result.startswith("FAIL")
        print(result, flush=True)
        if state == "ready" and info["left_out"]:
            print(f"    not copied: {', '.join(info['left_out'])}")
    print()
    status()
    others()
    sys.exit(1 if failed else 0)


def status():
    for name in ["vector-testnet", *TARGETS, "vllm", "cron"]:
        enabled = systemctl("is-enabled", name) or "not a service"
        print(f"{name:16} {systemctl('is-active', name):10} after reboot: {enabled}")


def remove():
    for name in TARGETS:
        unit = UNITS / f"{name}.service"
        if unit.exists():
            systemctl("disable", "--now", name)
            unit.unlink()
            (SETTINGS / f"{name}.env").unlink(missing_ok=True)
            print(f"{name}: stopped and removed")
    systemctl("daemon-reload")


if __name__ == "__main__":
    commands = {"plan": plan, "install": install, "status": status, "remove": remove}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit("use: sudo python3 server_autostart.py plan|install|status|remove")
    if os.geteuid() != 0:
        sys.exit("run this with sudo")
    commands[sys.argv[1]]()
