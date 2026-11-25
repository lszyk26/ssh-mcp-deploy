# ssh-mcp-deploy

[ssh-mcp](https://github.com/lszyk26/ssh-mcp) 的**一键部署包**（公开发布用）。
纯 Python 标准库实现的服务器运维 MCP：在本机执行命令 / 文件 / 服务 / Docker / 网络诊断 / 备份，供远程 AI 客户端调用。

## 一键安装

```bash
curl -fsSL https://raw.githubusercontent.com/lszyk26/ssh-mcp-deploy/main/install.sh | sudo bash -s -- --name=my-server
```

镜像（GitHub 拉不动时用）：

```bash
curl -fsSL https://cdn.jsdelivr.net/gh/lszyk26/ssh-mcp-deploy@main/install.sh | sudo bash -s -- --name=my-server
```

## 常用参数

| 参数 | 说明 |
|---|---|
| `--name=<标签>` | 服务器标签，写进 systemd 描述 |
| `--port=<端口>` | 监听端口，默认 9090 |
| `--token=<token>` | 指定访问 token，不给则随机生成 |
| `--domain=<域名>` | 顺带配 nginx + Let's Encrypt，走 `https://域名/mcp` |
| `--dir=<目录>` | 安装目录，默认 `/opt/ssh-mcp` |
| `--no-firewall` / `--no-systemd` | 不改防火墙 / 只落盘不装服务 |

装完会直接打印可粘贴的 `http(s)://…/mcp?token=…`。重复执行 = 升级，token 与配置保留，旧文件留 `.bak-install-*`。

## 说明

- 支持 Debian/Ubuntu、RHEL/CentOS/Rocky、Alpine（自动装 python3/curl，PyYAML 可选）。
- 默认生成随机 token 并强制鉴权；服务以 systemd 常驻，日志在 `/var/log/ssh-mcp.log`。
- 自检会打印加载到的工具数（完整版 59 个）。
- 安装脚本会依次尝试 GitHub raw → jsDelivr → 自建站 拉取程序文件，任一可用即可。
