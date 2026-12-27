# 单台 VPS 轻量监控（vps-netmon）

一个零第三方依赖的 Python 监控探针（内置 SQLite3 存储）+ 一键安装脚本。前后端都在 VPS 上：
探针每 3 秒采样，内置网页每 3 秒刷新，浏览器点开链接就能看。

## 文件

- `netmon.py`：探针本体（SQLite3 存储、系统规格/默认网卡自动识别、后台异步 ping、数据与信息接口；内置简易网页兜底）
- `index.html`：完整前端（三页：网络性能 / 系统资源 / 数据传输量，四档时间范围，3 秒刷新）。探针优先读同目录的 `index.html` 返回，改界面只换文件、不用重启探针
- `install.sh`：一键安装脚本

## 部署（在 VPS 上执行一次）

### 1. 先放行 TCP 8899 端口（最容易漏）

- **云厂商控制台**：在服务器的安全组 / 防火墙入站规则中放行 `TCP 8899`。
- **VPS 本机防火墙**（如果系统开启了防火墙，按系统执行其一）：

  ```bash
  # Ubuntu / Debian (ufw)
  sudo ufw allow 8899/tcp

  # CentOS / Rocky / AlmaLinux (firewalld)
  sudo firewall-cmd --permanent --add-port=8899/tcp && sudo firewall-cmd --reload
  ```

### 2. 拉取代码并运行安装脚本

```bash
git clone https://github.com/basaltkettle/vps-netmon.git
cd vps-netmon
sudo bash install.sh
```

脚本会自动：检查 root 和 `python3` → 把 `netmon.py` 和 `index.html` 放到 `/opt/netmon/` →
生成 24 位随机令牌（存 `/opt/netmon/token`，重装复用）→ 提示输入月流量额度 GB（存 `/opt/netmon/quota`，回车默认 600，输 `0` 表示不限）→ 写 systemd 服务文件（通过环境变量传入配置）→ 启动并设开机自启 → 打印访问链接。

之后在浏览器打开 `http://服务器IP:8899/令牌/` 就能看，不需要安装任何东西。

支持的可选环境变量：

- `NETMON_PORT`：监听端口，默认 `8899`（改端口时记得同步放行对应端口）
- `NETMON_QUOTA_GB`：月流量额度（GB，非交互式部署时使用，`0` 表示不限）
- `NETMON_IFACE`：手动指定监控网卡（默认自动读取路由出口网卡）

## 说明

- 数据库使用 Python 自带的 SQLite3（WAL 模式），位置在 `/opt/netmon/data.db`：
  - 原始 3 秒采样保留 36 小时；每分钟自动聚合并保留 35 天。
  - 月流量采用正向增量累计（`monthly_traffic` 表），VPS 重启后不会清零或变负。
- 自动读取 VPS 操作系统、CPU 核数、内存总量、根目录磁盘总量和默认出口网卡，通过 `/{令牌}/info.json` 提供给前端展示。
- ping 目标固定为腾讯 DNS `119.29.29.29`，在独立后台线程执行，不会阻塞 3 秒采样周期。
- 卸载：`systemctl disable --now netmon && rm -rf /opt/netmon /etc/systemd/system/netmon.service`
