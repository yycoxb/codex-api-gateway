# mafei-jumpbox-mcp

`mafei-jumpbox-mcp` 是一个本机运行的 MCP server，用公司 Windows 电脑 `mafei` 作为授权跳板机：

```text
Codex 本机 MCP 进程 -> Tailscale/OpenSSH -> mafei(Windows) -> mafei 上已有 SSH 配置/密钥 -> 公司内网 Linux 服务器
```

设计边界：

- 只访问 `config/mafei-jumpbox.json` allowlist 中的 `mafei` 和 target profile。
- 不读取 Windows Credential Manager、浏览器密码或 SSH 私钥内容。
- 本机只保存连接 `mafei` 所需的用户名/host/可选 SSH key path；内网 target 私钥应留在 `mafei` 上已有 SSH 配置里。
- 不提供内网扫描工具；`nmap`/`masscan`/`zmap` 等命令会被拒绝。
- 删除、kill、覆盖传输、停止 tunnel 等危险操作需要 `confirmed=true`。
- 输出会做 token/private-key/API-key 风格脱敏。

## 1. 配置 mafei

复制示例：

```powershell
Copy-Item E:\codex-api-gateway\config\mafei-jumpbox.example.json E:\codex-api-gateway\config\mafei-jumpbox.json
notepad E:\codex-api-gateway\config\mafei-jumpbox.json
```

最小字段：

```json
{
  "mafei": {
    "transport": "ssh",
    "host": "mafei.tailnet.example.ts.net",
    "user": "your-windows-user",
    "port": 22,
    "ssh_key_path": "%USERPROFILE%\\.ssh\\id_ed25519_mafei",
    "default_workdir": "C:\\Users\\your-windows-user",
    "allowed_workdirs": ["C:\\Users\\your-windows-user"],
    "staging_dir": "C:\\Users\\your-windows-user\\.mafei-jumpbox-mcp\\staging"
  },
  "targets": {
    "gpu-a": {
      "ssh_alias": "gpu-a",
      "host": "10.0.0.12",
      "user": "ubuntu",
      "default_workdir": "/home/ubuntu",
      "repo_root": "/home/ubuntu",
      "allowed_workdirs": ["/home/ubuntu", "/data"],
      "repo_workdirs": {
        "myrepo": "/home/ubuntu/myrepo"
      }
    }
  }
}
```

说明：

- `mafei.transport` 支持：
  - `ssh`：本机 OpenSSH 连接 Tailscale hostname/IP 上的 mafei。
  - `tailscale_ssh`：使用 `tailscale ssh user@host` 执行命令；文件传输和 tunnel 仍建议使用 OpenSSH。
- `targets.*.ssh_alias` 优先使用 mafei 上的 SSH alias（例如 mafei 的 `~/.ssh/config`）。
- `targets.*` 不允许配置 `password`、`ssh_key_path`、`private_key` 等字段。
- `allowed_workdirs` 用来限制 cwd、日志和传输目标路径。

## 2. 在 Codex 中注册 MCP

在 Codex MCP 配置中增加一个 stdio server（路径按你的仓库位置调整）：

```json
{
  "mcpServers": {
    "mafei-jumpbox": {
      "command": "python",
      "args": ["E:\\codex-api-gateway\\mcp\\mafei-jumpbox-mcp\\server.py"],
      "env": {
        "MAFEI_JUMPBOX_CONFIG": "E:\\codex-api-gateway\\config\\mafei-jumpbox.json"
      }
    }
  }
}
```

## 3. 示例调用

```text
health_check({"target_profile":"gpu-a"})
run_on_mafei({"command":"hostname"})
run_via_mafei({"target_profile":"gpu-a","command":"hostname && pwd"})
check_gpu({"target_profile":"gpu-a"})
tail_log({"target_profile":"gpu-a","repo_name":"myrepo","log_name":"train.log","lines":80})
```

传文件先 dry-run：

```text
transfer_file({
  "direction":"local_to_target",
  "target_profile":"gpu-a",
  "local_path":"E:\\work\\input.txt",
  "remote_path":"/home/ubuntu/myrepo/input.txt",
  "dry_run":true
})
```

覆盖目标文件需要：

```json
{"overwrite": true, "confirmed": true}
```

两跳传输默认不删除 mafei staging 文件；如果要自动清理 staging 文件，设置 `cleanup_temp=true`，并同时设置 `confirmed=true`。

## 4. Tunnel（可选）

```text
start_tunnel({"name":"gpu-a-web","target_profile":"gpu-a","local_port":18080,"target_port":8080})
list_tunnels({})
stop_tunnel({"name":"gpu-a-web","confirmed":true})
```

`tunnel` 使用 OpenSSH `-L`，只绑定 `localhost/127.0.0.1/::1`，且只能转发到 allowlist target。

## 5. 本地快速验证

```powershell
python -m py_compile E:\codex-api-gateway\mcp\mafei-jumpbox-mcp\server.py
$env:MAFEI_JUMPBOX_CONFIG='E:\codex-api-gateway\config\mafei-jumpbox.json'
# 在 Codex 中调用 health_check dry_run 或真实 health_check
```

真实验收建议顺序：

1. `health_check({"dry_run":true})` 验证配置可读取且已脱敏。
2. `health_check({"target_profile":"gpu-a"})` 验证本机到 mafei、mafei 到 target。
3. `run_on_mafei({"command":"hostname"})`。
4. `run_via_mafei({"target_profile":"gpu-a","command":"hostname && pwd"})`。
5. `check_gpu({"target_profile":"gpu-a"})`。
6. `tail_log(...)`。
