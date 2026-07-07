#!/usr/bin/env python3
"""mafei-jumpbox-mcp: local MCP server that uses mafei as an allowlisted jumpbox."""
from __future__ import annotations

import base64
import json
import os
import pathlib
import posixpath
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

SERVER_NAME = "mafei-jumpbox-mcp"
SERVER_VERSION = "0.1.0"
HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
MAX_TIMEOUT = 3600
MAX_TEXT = 60000
MAX_LINES = 2000
DEFAULT_STATE = HERE / ".state" / "tunnels.json"

class McpError(Exception):
    pass
class ConfigError(McpError):
    pass
class SafetyError(McpError):
    def __init__(self, msg, details=None):
        super().__init__(msg); self.details = details

def expand_local(p):
    if not p: return p
    p = os.path.expanduser(str(p))
    p = re.sub(r"%([^%]+)%", lambda m: os.environ.get(m.group(1), m.group(0)), p)
    p = re.sub(r"\$\{([^}]+)\}", lambda m: os.environ.get(m.group(1), m.group(0)), p)
    return p

def redact_path(p):
    if not p: return p
    s = str(p); home = str(pathlib.Path.home())
    return "%USERPROFILE%" + s[len(home):] if s.lower().startswith(home.lower()) else s

def redact_text(x):
    if x is None: return ""
    s = str(x)
    s = re.sub(r"-----BEGIN [^-]*(?:PRIVATE KEY|OPENSSH PRIVATE KEY)[\s\S]*?-----END [^-]*(?:PRIVATE KEY|OPENSSH PRIVATE KEY)-----", "<redacted-private-key>", s, flags=re.I)
    s = re.sub(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}", r"\1<redacted>", s, flags=re.I)
    s = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "sk-<redacted>", s)
    s = re.sub(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b", "gh<redacted>", s)
    s = re.sub(r"\b(api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|authorization|password|passwd|pwd|secret|client[_-]?secret)\b\s*[:=]\s*(['\"]?)[^'\"\s,;]+\2", r"\1=<redacted>", s, flags=re.I)
    s = re.sub(r"\b[A-Za-z0-9+/]{48,}={0,2}\b", "<redacted-long-token>", s)
    return s

def trunc(s, n=MAX_TEXT):
    s = redact_text(s)
    return s if len(s) <= n else s[:n] + f"\n...<truncated {len(s)-n} chars>"

def red(o):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if re.search(r"password|passwd|token|secret|private|credential", k, re.I): out[k] = "<redacted>"
            elif re.search(r"ssh_key_path|identity_file|key_path|state_file", k, re.I): out[k] = None if v in (None, "") else (v if isinstance(v, str) and v.startswith("<redacted-path") else (f"<redacted-path:{pathlib.PurePath(str(v)).name}>" if isinstance(v, str) else "<redacted-path>"))
            else: out[k] = red(v)
        return out
    if isinstance(o, list): return [red(v) for v in o]
    return redact_text(o) if isinstance(o, str) else o

def timeout(v, default=30):
    if v in (None, ""): return default
    try: n = int(float(v))
    except Exception: raise SafetyError("timeout_seconds must be positive")
    if n <= 0: raise SafetyError("timeout_seconds must be positive")
    return min(n, MAX_TIMEOUT)

def limit(v, default, cap):
    if v in (None, ""): return default
    try: n = int(float(v))
    except Exception: raise SafetyError("limit/lines must be positive")
    if n <= 0: raise SafetyError("limit/lines must be positive")
    return min(n, cap)

def safe_name(v, label):
    if not isinstance(v, str) or not v or not re.fullmatch(r"[A-Za-z0-9_.-]+", v):
        raise SafetyError(f"{label} may only contain letters, digits, dot, underscore, dash")
    return v

def no_nul(v, label):
    if not isinstance(v, str) or not v.strip(): raise SafetyError(f"{label} must be a non-empty string")
    if "\0" in v: raise SafetyError(f"{label} must not contain NUL bytes")
    return v

BLOCKED = [r"(^|[\s;&|])nmap([\s;&|]|$)", r"(^|[\s;&|])masscan([\s;&|]|$)", r"(^|[\s;&|])zmap([\s;&|]|$)", r"(^|[\s;&|])arp-scan([\s;&|]|$)", r"(^|[\s;&|])netdiscover([\s;&|]|$)"]
DANGER = [(r"\bRemove-Item\b|\brm\s+-(?:[^\s]*[rRfF]|[^\s]*f[^\s]*r)", "delete/remove command"), (r"\bdel\b|\berase\b|\brmdir\b|\brd\b", "delete/remove command"), (r"\bStop-Process\b|\btaskkill\b|\bkillall\b|\bpkill\b|(^|[\s;&|])kill\s+-?\d*", "process termination command"), (r"\bshutdown\b|\breboot\b|\bRestart-Computer\b|\bStop-Computer\b", "host shutdown/restart command"), (r"\bformat\b|\bdiskpart\b|\bmkfs\b|\bdd\s+if=", "disk destructive command"), (r"\breg\s+delete\b|\bSet-ItemProperty\b", "registry/config mutation command"), (r"\bSet-Content\b|\bOut-File\b(?![^\n]*-Append)", "file overwrite command")]

def inspect_cmd(cmd, confirmed=False):
    no_nul(cmd, "command")
    if len(cmd) > 20000: raise SafetyError("command is too long")
    for pat in BLOCKED:
        if re.search(pat, cmd, re.I): raise SafetyError("network scanning commands are not exposed by this MCP")
    reasons = sorted({why for pat, why in DANGER if re.search(pat, cmd, re.I)})
    if reasons and not confirmed: raise SafetyError("Command looks destructive and requires confirmed=true", {"reasons": reasons})
    return reasons

def psq(s): return "'" + str(s).replace("'", "''") + "'"
def shq(s): return "'" + str(s).replace("'", "'\\''") + "'"
def is_win_abs(p): return isinstance(p, str) and (re.match(r"^[A-Za-z]:[\\/]", p) or re.match(r"^\\\\[^\\/]+[\\/][^\\/]+", p))
def is_posix_abs(p): return isinstance(p, str) and p.startswith("/")
def win_norm(p): return str(p).replace("/", "\\").rstrip("\\").lower()
def posix_norm(p): return posixpath.normpath(str(p).replace("\\", "/")).rstrip("/") or "/"
def under_win(p, root):
    p, root = win_norm(p), win_norm(root); return p == root or p.startswith(root + "\\")
def under_posix(p, root):
    p, root = posix_norm(p), posix_norm(root); return p == root or p.startswith(root + "/")

def cfg_candidates():
    vals = []
    if os.environ.get("MAFEI_JUMPBOX_CONFIG"): vals.append(pathlib.Path(expand_local(os.environ["MAFEI_JUMPBOX_CONFIG"])).resolve())
    vals += [pathlib.Path.cwd()/"config"/"mafei-jumpbox.json", REPO_ROOT/"config"/"mafei-jumpbox.json", HERE/"config"/"mafei-jumpbox.json"]
    out=[]
    for v in vals:
        if v not in out: out.append(v)
    return out

def load_cfg():
    for p in cfg_candidates():
        if p.exists():
            try: raw = json.loads(p.read_text("utf-8-sig"))
            except Exception as e: raise ConfigError(f"Failed to read config {redact_path(p)}: {e}")
            return norm_cfg(raw, p)
    raise ConfigError("Config not found. Checked: " + ", ".join(redact_path(p) for p in cfg_candidates()))

def norm_cfg(raw, path):
    if not isinstance(raw, dict): raise ConfigError("Config must be a JSON object")
    m = dict(raw.get("mafei") or {})
    if not m.get("host"): raise ConfigError("mafei.host is required")
    m.setdefault("transport", "ssh")
    if m["transport"] not in ("ssh", "tailscale_ssh"): raise ConfigError("mafei.transport must be ssh or tailscale_ssh")
    m["port"] = int(m.get("port") or 22); m.setdefault("ssh_binary", "ssh"); m.setdefault("scp_binary", "scp"); m.setdefault("tailscale_binary", "tailscale"); m.setdefault("powershell_path", "powershell")
    if m.get("ssh_key_path"): m["ssh_key_path"] = expand_local(m["ssh_key_path"])
    if m.get("default_workdir") and not is_win_abs(m["default_workdir"]): raise ConfigError("mafei.default_workdir must be an absolute Windows path")
    if m.get("staging_dir") and not is_win_abs(m["staging_dir"]): raise ConfigError("mafei.staging_dir must be an absolute Windows path")
    m["allowed_workdirs"] = list(m.get("allowed_workdirs") or ([m["default_workdir"]] if m.get("default_workdir") else []))
    for d in m["allowed_workdirs"]:
        if not is_win_abs(d): raise ConfigError("mafei.allowed_workdirs entries must be absolute Windows paths")
    ssh = dict(raw.get("ssh") or {}); ssh["connect_timeout_seconds"] = timeout(ssh.get("connect_timeout_seconds"), 8); ssh.setdefault("strict_host_key_checking", "accept-new"); ssh.setdefault("extra_options", [])
    targets = {}
    src = raw.get("targets") or {}
    items = [(x.get("profile") or x.get("name"), x) for x in src] if isinstance(src, list) else list(src.items()) if isinstance(src, dict) else []
    for name, t in items:
        safe_name(name, "target profile")
        if not isinstance(t, dict): raise ConfigError(f"target {name} must be an object")
        for k in ("password", "private_key", "privateKey", "ssh_key_path", "identity_file", "keyFile", "key_path"):
            if k in t: raise ConfigError(f"target {name} must not contain {k}; use mafei-side SSH config/keys")
        tt = dict(t); tt["profile"] = name
        if not (tt.get("ssh_alias") or tt.get("host")): raise ConfigError(f"target {name} requires ssh_alias or host")
        if tt.get("port") is not None: tt["port"] = int(tt["port"])
        for key in ("default_workdir", "repo_root"):
            if tt.get(key) and not is_posix_abs(tt[key]): raise ConfigError(f"target {name}.{key} must be absolute POSIX")
        tt["allowed_workdirs"] = list(tt.get("allowed_workdirs") or [x for x in (tt.get("default_workdir"), tt.get("repo_root")) if x])
        for d in tt["allowed_workdirs"]:
            if not is_posix_abs(d): raise ConfigError(f"target {name}.allowed_workdirs entries must be absolute POSIX")
        tt["repo_workdirs"] = dict(tt.get("repo_workdirs") or {})
        for r, d in tt["repo_workdirs"].items():
            safe_name(r, "repo_name")
            if not is_posix_abs(d): raise ConfigError(f"repo_workdirs.{r} must be absolute POSIX")
        tt.setdefault("remote_python", "python3"); tt.setdefault("ssh_binary", "ssh"); tt.setdefault("scp_binary", "scp")
        targets[name] = tt
    return {"path": str(path), "mafei": m, "ssh": ssh, "targets": targets, "tunnels": dict(raw.get("tunnels") or {})}

def mafei_dest(c):
    m = c["mafei"]; return f"{m['user']}@{m['host']}" if m.get("user") else m["host"]
def target_dest(t): return t.get("ssh_alias") or (f"{t['user']}@{t['host']}" if t.get("user") else t.get("host"))

def mafei_inv(c, remote_args):
    m, ssh = c["mafei"], c["ssh"]
    if m["transport"] == "tailscale_ssh": return [m["tailscale_binary"], "ssh", mafei_dest(c), *remote_args]
    args = [m["ssh_binary"], "-o", "BatchMode=yes", "-o", f"ConnectTimeout={ssh['connect_timeout_seconds']}"]
    if ssh.get("strict_host_key_checking"): args += ["-o", f"StrictHostKeyChecking={ssh['strict_host_key_checking']}"]
    for opt in ssh.get("extra_options") or []: args += ["-o", str(opt)]
    if m.get("port"): args += ["-p", str(m["port"])]
    if m.get("ssh_key_path"): args += ["-i", m["ssh_key_path"]]
    return args + [mafei_dest(c), *remote_args]

def run_proc(args, to=30):
    start = time.time()
    try:
        p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=to, stdin=subprocess.DEVNULL)
        return {"ok": p.returncode == 0, "exit_code": p.returncode, "signal": None, "timed_out": False, "duration_ms": int((time.time()-start)*1000), "stdout": trunc(p.stdout), "stderr": trunc(p.stderr)}
    except subprocess.TimeoutExpired as e:
        return {"ok": False, "exit_code": None, "signal": "timeout", "timed_out": True, "duration_ms": int((time.time()-start)*1000), "stdout": trunc(e.stdout or ""), "stderr": trunc(e.stderr or "timeout")}
    except Exception as e:
        return {"ok": False, "exit_code": None, "signal": None, "timed_out": False, "duration_ms": int((time.time()-start)*1000), "stdout": "", "stderr": trunc(str(e))}

def ps_prelude(): return "$ProgressPreference='SilentlyContinue'\ntry{[Console]::OutputEncoding=[Text.Encoding]::UTF8}catch{}\ntry{[Console]::InputEncoding=[Text.Encoding]::UTF8}catch{}\n"
def run_mafei_ps(c, script, to=30):
    enc = base64.b64encode((ps_prelude()+script).encode("utf-16le")).decode()
    return run_proc(mafei_inv(c, [c["mafei"]["powershell_path"], "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]), to)

def target_ssh_script(c, t, remote_cmd):
    args = ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={c['ssh']['connect_timeout_seconds']}"]
    if c["ssh"].get("strict_host_key_checking"): args += ["-o", f"StrictHostKeyChecking={c['ssh']['strict_host_key_checking']}"]
    if not t.get("ssh_alias") and t.get("port"): args += ["-p", str(t["port"])]
    args += [target_dest(t), remote_cmd]
    return "$sshArgs=@(" + ",".join(psq(a) for a in args) + f")\n& {psq(t.get('ssh_binary','ssh'))} @sshArgs\nexit $LASTEXITCODE"

def target_scp_script(c, t, src, dst):
    args = ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={c['ssh']['connect_timeout_seconds']}"]
    if c["ssh"].get("strict_host_key_checking"): args += ["-o", f"StrictHostKeyChecking={c['ssh']['strict_host_key_checking']}"]
    if not t.get("ssh_alias") and t.get("port"): args += ["-P", str(t["port"])]
    args += [src, dst]
    return "$scpArgs=@(" + ",".join(psq(a) for a in args) + f")\n& {psq(t.get('scp_binary','scp'))} @scpArgs\nexit $LASTEXITCODE"

def target(c, prof):
    if not prof and len(c["targets"]) == 1: prof = next(iter(c["targets"]))
    if not prof: raise SafetyError("target_profile is required")
    safe_name(prof, "target_profile")
    if prof not in c["targets"]: raise SafetyError(f"target_profile is not allowlisted: {prof}")
    return c["targets"][prof]

def mafei_wd(c, wd):
    wd = wd or c["mafei"].get("default_workdir") or ""
    if not wd: return ""
    if not is_win_abs(wd): raise SafetyError("mafei workdir must be absolute Windows path")
    roots = c["mafei"].get("allowed_workdirs") or []
    if roots and not any(under_win(wd, r) for r in roots): raise SafetyError("workdir is outside mafei.allowed_workdirs")
    return wd

def target_wd(t, wd=None, repo=None):
    if not wd and repo:
        safe_name(repo, "repo_name"); wd = t.get("repo_workdirs",{}).get(repo) or (str(pathlib.PurePosixPath(t["repo_root"]) / repo) if t.get("repo_root") else "")
    wd = wd or t.get("default_workdir") or ""
    if not wd: return ""
    if not is_posix_abs(wd): raise SafetyError("target workdir must be absolute POSIX path")
    wd = posix_norm(wd); roots = t.get("allowed_workdirs") or []
    if roots and not any(under_posix(wd, r) for r in roots): raise SafetyError("workdir is outside target.allowed_workdirs")
    return wd

def target_path(t, p, label="remote_path"):
    no_nul(p, label)
    if not is_posix_abs(p): raise SafetyError(f"{label} must be absolute POSIX path")
    p = posix_norm(p); roots = t.get("allowed_workdirs") or []
    if roots and not any(under_posix(p, r) for r in roots): raise SafetyError(f"{label} outside target.allowed_workdirs")
    return p

def mafei_path(c, p, label="mafei_path"):
    no_nul(p, label)
    if not is_win_abs(p): raise SafetyError(f"{label} must be absolute Windows path")
    roots = c["mafei"].get("allowed_workdirs") or []
    if roots and not any(under_win(p, r) for r in roots): raise SafetyError(f"{label} outside mafei.allowed_workdirs")
    return p

def run_via(c, t, cmd, wd=None, repo=None, to=30):
    w = target_wd(t, wd, repo); inner = f"cd {shq(w)} && {cmd}" if w else cmd
    return run_mafei_ps(c, target_ssh_script(c, t, "bash -lc " + shq(inner)), to)

def pub_target(t):
    return red({k:t.get(k) for k in ("profile","ssh_alias","host","user","port","default_workdir","repo_root","allowed_workdirs","remote_python")} | {"repo_names": list((t.get("repo_workdirs") or {}).keys())})
def pub_mafei(c):
    m=c["mafei"]; return red({k:m.get(k) for k in ("host","user","port","transport","default_workdir","allowed_workdirs","ssh_key_path")})

# Tool handlers

def health_check(a):
    c=load_cfg(); to=timeout(a.get("timeout_seconds"),12); profs=[a["target_profile"]] if a.get("target_profile") else list(c["targets"])
    out={"ok":False,"config_path":redact_path(c["path"]),"mafei":pub_mafei(c),"targets":[]}
    if a.get("dry_run"):
        out.update(ok=True,dry_run=True); out["mafei"]["reachable"]="not_checked_dry_run"; out["targets"]=[pub_target(target(c,p)) for p in profs]; return out
    r=run_mafei_ps(c,"hostname",to); out["mafei"].update(reachable=r["ok"],hostname=(r["stdout"].strip().splitlines() or [""])[0],error=None if r["ok"] else (r["stderr"] or r["stdout"]))
    for p in profs:
        t=target(c,p); pt=pub_target(t)
        if not r["ok"]: pt.update(reachable=False,skipped="mafei_unreachable")
        else:
            rr=run_via(c,t,"hostname && pwd",t.get("default_workdir"),to=to); lines=rr["stdout"].strip().splitlines()
            pt.update(reachable=rr["ok"],hostname=lines[0] if lines else "",pwd=lines[1] if len(lines)>1 else "",error=None if rr["ok"] else (rr["stderr"] or rr["stdout"]))
        out["targets"].append(pt)
    out["ok"]=bool(out["mafei"].get("reachable")) and all(x.get("reachable") is not False for x in out["targets"]); return out

def list_targets(a):
    c=load_cfg(); return {"ok":True,"mafei":pub_mafei(c),"targets":[pub_target(t) for t in c["targets"].values()]}

def run_on_mafei(a):
    c=load_cfg(); cmd=a.get("command"); to=timeout(a.get("timeout_seconds"),30); reasons=inspect_cmd(cmd,bool(a.get("confirmed"))); wd=mafei_wd(c,a.get("workdir"))
    if a.get("dry_run"): return {"ok":True,"dry_run":True,"target":"mafei","workdir":wd,"timeout_seconds":to,"dangerous_reasons":reasons,"command_preview":trunc(cmd,1000)}
    script=(f"Set-Location -LiteralPath {psq(wd)}\n" if wd else "")+cmd+"\nexit $LASTEXITCODE"
    return run_mafei_ps(c,script,to) | {"target":"mafei","workdir":wd,"dangerous_reasons":reasons}

def run_via_mafei(a):
    c=load_cfg(); t=target(c,a.get("target_profile")); cmd=a.get("command"); to=timeout(a.get("timeout_seconds"),30); reasons=inspect_cmd(cmd,bool(a.get("confirmed"))); wd=target_wd(t,a.get("workdir"),a.get("repo_name"))
    if a.get("dry_run"): return {"ok":True,"dry_run":True,"target_profile":t["profile"],"workdir":wd,"timeout_seconds":to,"dangerous_reasons":reasons,"command_preview":trunc(cmd,1000),"target":pub_target(t)}
    return run_via(c,t,cmd,wd,to=to) | {"target_profile":t["profile"],"workdir":wd,"dangerous_reasons":reasons}

def check_gpu(a):
    c=load_cfg(); t=target(c,a.get("target_profile")); to=timeout(a.get("timeout_seconds"),30)
    cmd="if ! command -v nvidia-smi >/dev/null 2>&1; then echo 'nvidia-smi not found' >&2; exit 127; fi\necho __MCP_GPU__\nnvidia-smi --query-gpu=index,name,memory.total,memory.used,memory.free,utilization.gpu --format=csv,noheader,nounits\necho __MCP_COMPUTE__\nnvidia-smi --query-compute-apps=pid,process_name,gpu_uuid,used_memory --format=csv,noheader,nounits 2>/dev/null || true"
    if a.get("dry_run"): return {"ok":True,"dry_run":True,"target_profile":t["profile"],"command_preview":"nvidia-smi summary"}
    r=run_via(c,t,cmd,t.get("default_workdir"),to=to)
    if r["ok"]:
        lines=r["stdout"].splitlines(); gi=lines.index("__MCP_GPU__") if "__MCP_GPU__" in lines else -1; pi=lines.index("__MCP_COMPUTE__") if "__MCP_COMPUTE__" in lines else len(lines)
        r["gpus"]=[dict(zip(["index","name","memory_total_mb","memory_used_mb","memory_free_mb","utilization_gpu_percent"],[x.strip() for x in line.split(",")])) for line in (lines[gi+1:pi] if gi>=0 else []) if line.strip()]
        r["processes"]=[dict(zip(["pid","process_name","gpu_uuid","used_memory_mb"],[x.strip() for x in line.split(",")])) for line in (lines[pi+1:] if pi<len(lines) else []) if line.strip()]
    return r | {"target_profile":t["profile"]}

def list_processes(a):
    c=load_cfg(); t=target(c,a.get("target_profile")); to=timeout(a.get("timeout_seconds"),30); n=limit(a.get("limit"),40,200); filters=[]
    if a.get("repo_name"): filters.append(target_wd(t,repo=a["repo_name"]))
    if a.get("contains"): filters.append(no_nul(a["contains"],"contains"))
    pipe="ps -eo pid,ppid,user,stat,etime,pcpu,pmem,args --sort=-pcpu"
    for f in filters: pipe += " | grep -F -- " + shq(f)
    cmd=pipe+f" | head -n {n+1}"
    if a.get("dry_run"): return {"ok":True,"dry_run":True,"target_profile":t["profile"],"filters":[redact_text(x) for x in filters],"limit":n,"command_preview":"ps filtered listing"}
    r=run_via(c,t,cmd,t.get("default_workdir"),to=to); return r | {"target_profile":t["profile"],"filters":[redact_text(x) for x in filters],"processes_text":r.get("stdout","")}

def rel_path(p,label):
    no_nul(p,label); pp=pathlib.PurePosixPath(p)
    if pp.is_absolute() or ".." in pp.parts: raise SafetyError(f"{label} must be relative and not traverse parents")
    return pp.as_posix().lstrip("./")

def log_path(t,a):
    if a.get("log_path"): return target_path(t,a["log_path"],"log_path")
    wd=target_wd(t,a.get("workdir"),a.get("repo_name"))
    if not wd: raise SafetyError("log_path or repo_name/workdir is required")
    return target_path(t,str(pathlib.PurePosixPath(wd)/"logs"/rel_path(a.get("log_name") or "nohup.out","log_name")),"log_path")

def tail_log(a):
    c=load_cfg(); t=target(c,a.get("target_profile")); to=timeout(a.get("timeout_seconds"),30); n=limit(a.get("lines"),80,MAX_LINES); lp=log_path(t,a); gp=""
    if a.get("grep"): gp=" | grep -F -- "+shq(no_nul(a["grep"],"grep"))+" || true"
    if a.get("dry_run"): return {"ok":True,"dry_run":True,"target_profile":t["profile"],"log_path":lp,"lines":n,"grep":redact_text(a.get("grep")) if a.get("grep") else None}
    r=run_via(c,t,f"test -f {shq(lp)} && tail -n {n} -- {shq(lp)}{gp}",t.get("default_workdir"),to=to); return r | {"target_profile":t["profile"],"log_path":lp,"lines":n}

def start_background_job(a):
    c=load_cfg(); t=target(c,a.get("target_profile")); to=timeout(a.get("timeout_seconds"),30); wd=target_wd(t,a.get("workdir"),a.get("repo_name"))
    if not wd: raise SafetyError("workdir or target.default_workdir is required")
    sc=no_nul(a.get("script"),"script"); sc=target_path(t,sc,"script") if is_posix_abs(sc) else "./"+rel_path(sc,"script")
    ln=rel_path(a.get("log_name") or (pathlib.PurePosixPath(sc).name+".log"),"log_name"); lp=target_path(t,str(pathlib.PurePosixPath(wd)/"logs"/ln),"log_path")
    gpu=str(a["gpu"]) if a.get("gpu") not in (None,"") else ""
    if gpu and not re.fullmatch(r"[0-9, -]+", gpu): raise SafetyError("gpu must look like CUDA_VISIBLE_DEVICES, e.g. 0 or 0,1")
    sargs=str(a.get("script_args") or "");
    if "\0" in sargs: raise SafetyError("script_args must not contain NUL bytes")
    cmd=f"mkdir -p {shq(str(pathlib.PurePosixPath(lp).parent))} && " + (f"CUDA_VISIBLE_DEVICES={shq(gpu)} " if gpu else "") + f"nohup {shq(t.get('remote_python','python3'))} -u {shq(sc)} {sargs} >> {shq(lp)} 2>&1 < /dev/null & echo $!"
    reasons=inspect_cmd(cmd,bool(a.get("confirmed")))
    if a.get("dry_run"): return {"ok":True,"dry_run":True,"target_profile":t["profile"],"workdir":wd,"script":sc,"log_path":lp,"gpu":gpu or None,"dangerous_reasons":reasons,"command_preview":trunc(cmd,1000)}
    r=run_via(c,t,cmd,wd,to=to); pid=next((x for x in r.get("stdout","").split() if x.isdigit()),None); return r | {"target_profile":t["profile"],"workdir":wd,"script":sc,"log_path":lp,"pid":int(pid) if pid else None}

def local_transfer_path(p, mode):
    no_nul(p,"local_path"); r=pathlib.Path(expand_local(p)).resolve(); home=pathlib.Path.home().resolve()
    for root in (home/".codex-api-gateway", home/".codex", home/".ssh"):
        try:
            if r == root or root in r.parents: raise SafetyError(f"Refusing to {mode} files under {redact_path(root)}")
        except RuntimeError: pass
    b=r.name.lower()
    if b in ("auth.json","accounts.json","config.json",".env") or b.endswith((".pem",".key")):
        raise SafetyError(f"Refusing to {mode} sensitive-looking local file {b}")
    return r

def scp_args(c):
    m,ssh=c["mafei"],c["ssh"]; a=[m.get("scp_binary","scp"),"-o","BatchMode=yes","-o",f"ConnectTimeout={ssh['connect_timeout_seconds']}"]
    if ssh.get("strict_host_key_checking"): a += ["-o",f"StrictHostKeyChecking={ssh['strict_host_key_checking']}"]
    for opt in ssh.get("extra_options") or []: a += ["-o",str(opt)]
    if m.get("port"): a += ["-P",str(m["port"])]
    if m.get("ssh_key_path"): a += ["-i",m["ssh_key_path"]]
    return a

def mafei_spec(c,p): return mafei_dest(c) + ":" + str(p).replace("\\", "/")
def targ_spec(t,p): return f"{target_dest(t)}:{p}"
def exists_mafei(c,p,to): return run_mafei_ps(c,f"if(Test-Path -LiteralPath {psq(mafei_path(c,p))}){{exit 0}}else{{exit 1}}",to)["exit_code"]==0
def exists_target(c,t,p,to): return run_via(c,t,"test -e "+shq(target_path(t,p)),t.get("default_workdir"),to=to)["exit_code"]==0

def overwrite_guard(exists, overwrite, confirmed, label):
    if exists and not overwrite: raise SafetyError(f"{label} already exists; pass overwrite=true and confirmed=true")
    if overwrite and not confirmed: raise SafetyError(f"overwrite=true for {label} requires confirmed=true")

def stage_path(c, name):
    m=c["mafei"]; base=m.get("staging_dir") or ((m.get("default_workdir","").rstrip("\\/")+"\\.mafei-jumpbox-mcp\\staging") if m.get("default_workdir") else "")
    if not base: raise SafetyError("mafei.staging_dir or mafei.default_workdir is required for two-hop transfers")
    mafei_path(c,base,"mafei.staging_dir"); safe=re.sub(r"[^A-Za-z0-9_.-]","_",pathlib.PurePath(str(name)).name or "payload")
    return base.rstrip("\\/")+f"\\{int(time.time())}-{os.getpid()}-{safe}"

def transfer_file(a):
    c=load_cfg(); direction=a.get("direction"); dirs={"local_to_mafei","mafei_to_local","local_to_target","target_to_local","mafei_to_target","target_to_mafei"}
    if direction not in dirs: raise SafetyError("direction must be one of "+", ".join(sorted(dirs)))
    to=timeout(a.get("timeout_seconds"),120); ow=bool(a.get("overwrite")); conf=bool(a.get("confirmed")); dry=bool(a.get("dry_run")); steps=[]
    if a.get("cleanup_temp") and not conf and not dry: raise SafetyError("cleanup_temp=true requires confirmed=true because it deletes the staging file on mafei")
    def local_dest(p):
        r=local_transfer_path(p,"write"); overwrite_guard(r.exists(),ow,conf,"local_path "+redact_path(r)); return r
    if direction=="local_to_mafei":
        lp=local_transfer_path(a.get("local_path"),"upload"); mp=mafei_path(c,a.get("mafei_path"))
        if not lp.is_file(): raise SafetyError("local_path must be an existing file")
        if not dry: overwrite_guard(exists_mafei(c,mp,to),ow,conf,"mafei_path "+mp)
        steps=[{"action":"scp_local_to_mafei","from":redact_path(lp),"to":mp}]
        if dry: return {"ok":True,"dry_run":True,"direction":direction,"overwrite":ow,"steps":steps}
        return run_proc([*scp_args(c),str(lp),mafei_spec(c,mp)],to) | {"direction":direction,"steps":steps}
    if direction=="mafei_to_local":
        mp=mafei_path(c,a.get("mafei_path")); lp=local_dest(a.get("local_path")); steps=[{"action":"scp_mafei_to_local","from":mp,"to":redact_path(lp)}]
        if dry: return {"ok":True,"dry_run":True,"direction":direction,"overwrite":ow,"steps":steps}
        if not exists_mafei(c,mp,to): raise SafetyError("mafei_path does not exist: "+mp)
        return run_proc([*scp_args(c),mafei_spec(c,mp),str(lp)],to) | {"direction":direction,"steps":steps}
    if direction in ("mafei_to_target","target_to_mafei"):
        t=target(c,a.get("target_profile")); mp=mafei_path(c,a.get("mafei_path")); rp=target_path(t,a.get("remote_path"))
        if not dry: overwrite_guard(exists_target(c,t,rp,to) if direction=="mafei_to_target" else exists_mafei(c,mp,to),ow,conf,("remote_path "+rp) if direction=="mafei_to_target" else ("mafei_path "+mp))
        src,dst=(mp,targ_spec(t,rp)) if direction=="mafei_to_target" else (targ_spec(t,rp),mp)
        steps=[{"action":"scp_"+direction,"target_profile":t["profile"],"from":src,"to":dst}]
        if dry: return {"ok":True,"dry_run":True,"direction":direction,"overwrite":ow,"steps":steps}
        return run_mafei_ps(c,target_scp_script(c,t,src,dst),to) | {"direction":direction,"target_profile":t["profile"],"steps":steps}
    if direction=="local_to_target":
        t=target(c,a.get("target_profile")); lp=local_transfer_path(a.get("local_path"),"upload"); rp=target_path(t,a.get("remote_path")); sp=stage_path(c,lp.name)
        if not lp.is_file(): raise SafetyError("local_path must be an existing file")
        if not dry: overwrite_guard(exists_target(c,t,rp,to),ow,conf,"remote_path "+rp)
        steps=[{"action":"ensure_mafei_staging_dir","path":str(pathlib.PureWindowsPath(sp).parent)},{"action":"scp_local_to_mafei_stage","from":redact_path(lp),"to":sp},{"action":"scp_mafei_stage_to_target","from":sp,"to":targ_spec(t,rp),"target_profile":t["profile"]}]
        if a.get("cleanup_temp"): steps.append({"action":"cleanup_mafei_stage","path":sp,"requires_confirmed":True})
        if dry: return {"ok":True,"dry_run":True,"direction":direction,"overwrite":ow,"steps":steps,"note":"cleanup_temp=false leaves staged file on mafei by default"}
        run_mafei_ps(c,"New-Item -ItemType Directory -Force -Path "+psq(str(pathlib.PureWindowsPath(sp).parent))+" | Out-Null",to)
        up=run_proc([*scp_args(c),str(lp),mafei_spec(c,sp)],to)
        if not up["ok"]: return up | {"direction":direction,"target_profile":t["profile"],"steps":steps,"stage_path":sp}
        cp=run_mafei_ps(c,target_scp_script(c,t,sp,targ_spec(t,rp)),to)
        if a.get("cleanup_temp"):
            if not conf: raise SafetyError("cleanup_temp=true requires confirmed=true because it deletes the staging file on mafei")
            run_mafei_ps(c,"Remove-Item -LiteralPath "+psq(sp)+" -Force",to)
        return cp | {"direction":direction,"target_profile":t["profile"],"steps":steps,"stage_path":sp}
    if direction=="target_to_local":
        t=target(c,a.get("target_profile")); rp=target_path(t,a.get("remote_path")); lp=local_dest(a.get("local_path")); sp=stage_path(c,lp.name)
        steps=[{"action":"ensure_mafei_staging_dir","path":str(pathlib.PureWindowsPath(sp).parent)},{"action":"scp_target_to_mafei_stage","from":targ_spec(t,rp),"to":sp,"target_profile":t["profile"]},{"action":"scp_mafei_stage_to_local","from":sp,"to":redact_path(lp)}]
        if a.get("cleanup_temp"): steps.append({"action":"cleanup_mafei_stage","path":sp,"requires_confirmed":True})
        if dry: return {"ok":True,"dry_run":True,"direction":direction,"overwrite":ow,"steps":steps,"note":"cleanup_temp=false leaves staged file on mafei by default"}
        if not exists_target(c,t,rp,to): raise SafetyError("remote_path does not exist: "+rp)
        run_mafei_ps(c,"New-Item -ItemType Directory -Force -Path "+psq(str(pathlib.PureWindowsPath(sp).parent))+" | Out-Null",to)
        cp=run_mafei_ps(c,target_scp_script(c,t,targ_spec(t,rp),sp),to)
        if not cp["ok"]: return cp | {"direction":direction,"target_profile":t["profile"],"steps":steps,"stage_path":sp}
        down=run_proc([*scp_args(c),mafei_spec(c,sp),str(lp)],to)
        if a.get("cleanup_temp"):
            if not conf: raise SafetyError("cleanup_temp=true requires confirmed=true because it deletes the staging file on mafei")
            run_mafei_ps(c,"Remove-Item -LiteralPath "+psq(sp)+" -Force",to)
        return down | {"direction":direction,"target_profile":t["profile"],"steps":steps,"stage_path":sp}

def state_path(c): return pathlib.Path(expand_local(c.get("tunnels",{}).get("state_file") or str(DEFAULT_STATE))).resolve()
def read_state(c):
    p=state_path(c)
    if not p.exists(): return p, []
    try: return p, list(json.loads(p.read_text("utf-8-sig")).get("tunnels") or [])
    except Exception: return p, []
def write_state(c, tunnels):
    p=state_path(c); p.parent.mkdir(parents=True,exist_ok=True); p.write_text(json.dumps({"tunnels":tunnels},indent=2),"utf-8")
def pid_running(pid):
    try: os.kill(int(pid),0); return True
    except Exception: return False
def port(v,label):
    n=int(v)
    if n<=0 or n>65535: raise SafetyError(f"{label} must be TCP port")
    return n

def start_tunnel(a):
    c=load_cfg(); t=target(c,a.get("target_profile")); lp=port(a.get("local_port"),"local_port"); tp=port(a.get("target_port"),"target_port"); bind=a.get("bind_host") or "127.0.0.1"
    if bind not in ("127.0.0.1","localhost","::1"): raise SafetyError("bind_host must be localhost/127.0.0.1/::1")
    if c["mafei"]["transport"]!="ssh": raise SafetyError('start_tunnel currently requires mafei.transport="ssh"')
    th=t.get("host") or t.get("ssh_alias"); name=safe_name(a.get("name") or f"{t['profile']}-{lp}-{tp}","name"); fwd=f"{bind}:{lp}:{th}:{tp}"
    inv=mafei_inv(c,[]); dest=inv[-1]; args=[*inv[:-1],"-N","-L",fwd,dest]
    if a.get("dry_run"): return {"ok":True,"dry_run":True,"name":name,"local":f"{bind}:{lp}","target_profile":t["profile"],"target":f"{th}:{tp}"}
    p, ts=read_state(c)
    if any(x.get("name")==name and pid_running(x.get("pid")) for x in ts): raise SafetyError("Tunnel name already running: "+name)
    proc=subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    rec={"name":name,"pid":proc.pid,"started_at":datetime.now(timezone.utc).isoformat(),"bind_host":bind,"local_port":lp,"target_profile":t["profile"],"target_host":th,"target_port":tp}
    write_state(c,[x for x in ts if x.get("name")!=name]+[rec]); return {"ok":True,"tunnel":rec}

def list_tunnels(a):
    c=load_cfg(); p,ts=read_state(c); return {"ok":True,"state_file":redact_path(p),"tunnels":[x | {"running":pid_running(x.get("pid"))} for x in ts]}

def stop_tunnel(a):
    c=load_cfg()
    if not a.get("confirmed"): raise SafetyError("stop_tunnel terminates an ssh process and requires confirmed=true")
    p,ts=read_state(c); wanted=None
    for x in ts:
        if (a.get("name") and x.get("name")==a.get("name")) or (a.get("pid") and int(x.get("pid") or -1)==int(a.get("pid"))): wanted=x; break
    if not wanted: raise SafetyError("Tunnel not found by name or pid")
    stopped=False
    if pid_running(wanted.get("pid")):
        os.kill(int(wanted["pid"]), signal.SIGTERM); stopped=True
    write_state(c,[x for x in ts if x is not wanted]); return {"ok":True,"stopped":stopped,"tunnel":wanted | {"running":False}}

TOOLS = [
 {"name":"health_check","description":"Check local-to-mafei and mafei-to-target connectivity with redacted output.","inputSchema":{"type":"object","properties":{"target_profile":{"type":"string"},"timeout_seconds":{"type":"number"},"dry_run":{"type":"boolean"}},"additionalProperties":False}},
 {"name":"list_targets","description":"List allowlisted mafei and target profiles with sensitive fields redacted.","inputSchema":{"type":"object","properties":{},"additionalProperties":False}},
 {"name":"run_on_mafei","description":"Run PowerShell on mafei. Destructive commands require confirmed=true.","inputSchema":{"type":"object","properties":{"command":{"type":"string"},"workdir":{"type":"string"},"timeout_seconds":{"type":"number"},"confirmed":{"type":"boolean"},"dry_run":{"type":"boolean"}},"required":["command"],"additionalProperties":False}},
 {"name":"run_via_mafei","description":"Run a Linux shell command on an allowlisted target via mafei-side SSH.","inputSchema":{"type":"object","properties":{"target_profile":{"type":"string"},"command":{"type":"string"},"workdir":{"type":"string"},"repo_name":{"type":"string"},"timeout_seconds":{"type":"number"},"confirmed":{"type":"boolean"},"dry_run":{"type":"boolean"}},"required":["target_profile","command"],"additionalProperties":False}},
 {"name":"check_gpu","description":"Run nvidia-smi on a target via mafei.","inputSchema":{"type":"object","properties":{"target_profile":{"type":"string"},"timeout_seconds":{"type":"number"},"dry_run":{"type":"boolean"}},"required":["target_profile"],"additionalProperties":False}},
 {"name":"list_processes","description":"List target processes with repo_name/contains filters.","inputSchema":{"type":"object","properties":{"target_profile":{"type":"string"},"repo_name":{"type":"string"},"contains":{"type":"string"},"limit":{"type":"number"},"timeout_seconds":{"type":"number"},"dry_run":{"type":"boolean"}},"required":["target_profile"],"additionalProperties":False}},
 {"name":"start_background_job","description":"Start a nohup Python job on a target and return PID/log path.","inputSchema":{"type":"object","properties":{"target_profile":{"type":"string"},"repo_name":{"type":"string"},"workdir":{"type":"string"},"script":{"type":"string"},"script_args":{"type":"string"},"gpu":{"type":"string"},"log_name":{"type":"string"},"timeout_seconds":{"type":"number"},"confirmed":{"type":"boolean"},"dry_run":{"type":"boolean"}},"required":["target_profile","script"],"additionalProperties":False}},
 {"name":"tail_log","description":"Tail a target log by log_path or repo_name/workdir + log_name.","inputSchema":{"type":"object","properties":{"target_profile":{"type":"string"},"log_path":{"type":"string"},"repo_name":{"type":"string"},"workdir":{"type":"string"},"log_name":{"type":"string"},"lines":{"type":"number"},"grep":{"type":"string"},"timeout_seconds":{"type":"number"},"dry_run":{"type":"boolean"}},"required":["target_profile"],"additionalProperties":False}},
 {"name":"transfer_file","description":"Transfer local<->mafei<->target. Overwrite/cleanup deletion require confirmed=true.","inputSchema":{"type":"object","properties":{"direction":{"type":"string","enum":["local_to_mafei","mafei_to_local","local_to_target","target_to_local","mafei_to_target","target_to_mafei"]},"target_profile":{"type":"string"},"local_path":{"type":"string"},"mafei_path":{"type":"string"},"remote_path":{"type":"string"},"overwrite":{"type":"boolean"},"cleanup_temp":{"type":"boolean"},"timeout_seconds":{"type":"number"},"confirmed":{"type":"boolean"},"dry_run":{"type":"boolean"}},"required":["direction"],"additionalProperties":False}},
 {"name":"start_tunnel","description":"Start localhost OpenSSH -L tunnel via mafei to an allowlisted target.","inputSchema":{"type":"object","properties":{"name":{"type":"string"},"target_profile":{"type":"string"},"local_port":{"type":"number"},"target_port":{"type":"number"},"bind_host":{"type":"string"},"dry_run":{"type":"boolean"}},"required":["target_profile","local_port","target_port"],"additionalProperties":False}},
 {"name":"stop_tunnel","description":"Stop a tunnel process created by start_tunnel. Requires confirmed=true.","inputSchema":{"type":"object","properties":{"name":{"type":"string"},"pid":{"type":"number"},"confirmed":{"type":"boolean"}},"required":["confirmed"],"additionalProperties":False}},
 {"name":"list_tunnels","description":"List tunnel records and running state.","inputSchema":{"type":"object","properties":{},"additionalProperties":False}},
]
HANDLERS={"health_check":health_check,"list_targets":list_targets,"run_on_mafei":run_on_mafei,"run_via_mafei":run_via_mafei,"check_gpu":check_gpu,"list_processes":list_processes,"start_background_job":start_background_job,"tail_log":tail_log,"transfer_file":transfer_file,"start_tunnel":start_tunnel,"stop_tunnel":stop_tunnel,"list_tunnels":list_tunnels}

def send(msg):
    b=json.dumps(msg,separators=(",",":"),ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: "+str(len(b)).encode()+b"\r\n\r\n"+b); sys.stdout.buffer.flush()

def tool_result(payload,is_error=False): return {"content":[{"type":"text","text":json.dumps(red(payload),indent=2,ensure_ascii=False)}],"isError":is_error}

def handle(m):
    mid=m.get("id"); method=m.get("method"); params=m.get("params") or {}
    if method=="initialize": return {"jsonrpc":"2.0","id":mid,"result":{"protocolVersion":params.get("protocolVersion","2024-11-05"),"capabilities":{"tools":{}},"serverInfo":{"name":SERVER_NAME,"version":SERVER_VERSION}}}
    if method=="ping": return {"jsonrpc":"2.0","id":mid,"result":{}}
    if method=="tools/list": return {"jsonrpc":"2.0","id":mid,"result":{"tools":TOOLS}}
    if method=="tools/call":
        name=params.get("name"); args=params.get("arguments") or {}; fn=HANDLERS.get(name)
        if not fn: return {"jsonrpc":"2.0","id":mid,"result":tool_result({"ok":False,"error":"Unknown tool: "+str(name)},True)}
        try: return {"jsonrpc":"2.0","id":mid,"result":tool_result(fn(args),False)}
        except Exception as e: return {"jsonrpc":"2.0","id":mid,"result":tool_result({"ok":False,"error_type":type(e).__name__,"error":str(e),"details":getattr(e,"details",None)},True)}
    return {"jsonrpc":"2.0","id":mid,"error":{"code":-32601,"message":"Method not found: "+str(method)}}

def main():
    buf=b""
    while True:
        chunk=sys.stdin.buffer.read1(4096)
        if not chunk: break
        buf += chunk
        while b"\r\n\r\n" in buf:
            head, rest = buf.split(b"\r\n\r\n",1)
            m=re.search(br"Content-Length:\s*(\d+)",head,re.I)
            if not m: buf=rest; continue
            n=int(m.group(1))
            if len(rest)<n: buf=head+b"\r\n\r\n"+rest; break
            body, buf = rest[:n], rest[n:]
            try: msg=json.loads(body.decode("utf-8"))
            except Exception as e: send({"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":"Parse error: "+redact_text(e)}}); continue
            if msg.get("id") is None: continue
            send(handle(msg))
if __name__=="__main__": main()

