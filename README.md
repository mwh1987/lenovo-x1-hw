# 联想 X1 硬件助手 (`lenovo-x1-hw`)

专为**联想 X1 个人云（GeminiLake N4020 + ITE IT8613E）**设计的飞牛 fnOS 原生 `.fpk` 应用。

- **免 SSH，安装即用**：应用中心安装即可自动完成硬件自检与底层守护部署；覆盖升级自动同步新版执行器并保留配置；卸载应用自动清理服务并恢复风扇默认转速
- **安全纵深防护**：内置 `IT8613E (0x8613)` + `INT3453:00` 硬件防呆校验（误装到其他机型会自动中止）；Web API 自动降权至 `nobody:nogroup` + `NoNewPrivs`，仅监听 `127.0.0.1:18613` 并复用飞牛登录鉴权
- **零外部依赖、零唤醒休眠盘**：纯 Python 3 标准库 + 原生 HTML/CSS/JS；休眠检测使用 `hdparm -C`，60 点趋势仅存内存环形缓冲区

---

## 界面预览（v1.2.0 实机数据）

| 总览面板（前面板实时镜像 · 电压/功耗/休眠诊断 · 5 盘位寻盘 · 60 点趋势） |
| :---: |
| ![总览面板](docs/screenshots/overview.png) |

| 灯光与休眠（夜间熄灯 · 心跳占空比预览） | 风扇温控（双曲线预览 · 0 RPM 静音停转） |
| :---: | :---: |
| ![灯光与休眠](docs/screenshots/leds.png) | ![风扇温控](docs/screenshots/fan.png) |

| 电源与唤醒（wakealarm 定时开关机 · WOL） | 按键与系统（蜂鸣器 · 硬件自检 · 备份） |
| :---: | :---: |
| ![电源与唤醒](docs/screenshots/power.png) | ![按键与系统](docs/screenshots/system.png) |

*(注：截图中网口 MAC 地址已脱敏处理。)*

---

## 用户安装说明（发给同款 X1 用户）

1. 前往本仓库 [Releases 页面](https://github.com/mwh1987/lenovo-x1-hw/releases/latest) 下载 `lenovo-x1-hw_1.2.0_x86.fpk`（可选核对 `.sha256` 校验文件）。
2. 打开飞牛 **应用中心 → 手动安装**，上传该 `.fpk`。
3. 安装时飞牛会提示「第三方未签名应用」及「高权限（root）运行」确认，点击继续即可（应用会在安装前自动校验 `IT8613E` + `INT3453:00`，非联想 X1 机型会被安全拒绝）。
4. 完成后直接从桌面打开 **「X1 硬件助手」** 使用，**无需 SSH 执行任何命令**。

> **小提示**：在应用中心「停用」本应用仅关闭 Web 界面，后台风扇温控与灯控仍继续保护硬件；「卸载」应用时将自动移除服务并恢复风扇默认转速。

---

## 目录结构

```text
lenovo-x1-hw/
├── build.sh                  # 一键校验 + API 冒烟测试 + 打包 + 生成 SHA-256
├── README.md                 # 使用与构建说明
├── .gitignore
├── dist/
│   └── lenovo-x1-hw_1.2.0_x86.fpk
└── fpk/
    ├── manifest              # 元数据（版本号、端口、disable_authorization_path）
    ├── ICON.PNG / ICON_256.PNG
    ├── config/
    │   ├── privilege         # run-as: root（lifecycle 托管 + API 自动降权 nobody）
    │   └── resource
    ├── cmd/
    │   ├── install_init      # 安装前硬件兼容预检（--probe）
    │   ├── install_callback  # 自动部署执行器并授权数据目录给 nobody
    │   ├── upgrade_callback  # 自动升级执行器并保留配置
    │   ├── uninstall_init    # 自动清理服务、恢复风扇默认转速与电源键行为
    │   └── main              # 以 setpriv (nobody + NoNewPrivs) 启停 Web API
    └── app/
        ├── src/
        │   ├── x1hw_executor.py  # Root 硬件执行器（含硬件防呆与 nmcli 转义修复）
        │   └── x1hw_server.py    # 127.0.0.1:18613 API 后端
        └── ui/
            ├── config            # 飞牛桌面应用入口（iframe + CGI）
            ├── index.cgi         # 同源反向代理 + 静态文件服务
            ├── index.html
            ├── styles.css
            ├── app.js
            └── images/
```

---

## 开发者构建与发版

### 环境依赖
- `/usr/local/bin/fnpack`（本地 `v1.2.3`）
- `python3`、`node`（用于 `node --check`）、`bash`、`sha256sum`

### 一键校验并打包
```bash
./build.sh
```

`build.sh` 自动完成：权限设置、清理 `__pycache__`、`py_compile` / `node --check` / `bash -n` 静态校验、API 冒烟测试、`fnpack build -d fpk`、输出 `dist/<appname>_<version>_<platform>.fpk` 及其 `SHA-256`。

### 发版清单
同步修改两处版本号后运行 `./build.sh`：
1. `fpk/manifest` 的 `version`（及 `changelog`）
2. `fpk/app/src/x1hw_executor.py` 的 `EXECUTOR_VERSION`

### 上传到 NAS
```bash
scp -o UserKnownHostsFile=/dev/null \
  dist/lenovo-x1-hw_1.2.0_x86.fpk \
  <user>@<nas-ip>:/vol1/1000/lenovo-x1-hw_1.2.0_x86.fpk
```

---

## 硬件映射速查（联想 X1 个人云）

- **SuperIO / EC**：ITE **IT8613E**（配置端口 `0x2e/0x2f`，EC 端口 `0x0a35/0x0a36`）
  - `STATUS` 白灯：`LDN 0x07`（常亮 / 熄灭 / 硬件呼吸 `0xf8=0x08, 0xdb=0xc4`）
  - 风扇控制：`LDN 0x04` PWM `0x6b / 0x73 / 0xa3`；`tach2=(0x19,0x0e)`、`tach3=(0x1a,0x0f)`
  - 检测到内核 `it87` 模块时自动让权
- **GPIO `INT3453:00`（动态 base，通常为 `512`）**
  - `DISK1` (`0000:01:00.0/ata3`)：白 `+21` / 橙 `+30`
  - `DISK2` (`0000:01:00.0/ata4`)：白 `+22` / 橙 `+31`
  - `DISK3` (`0000:01:00.0/ata5`)：白 `+23` / 橙 `+32`
  - `DISK4` (`0000:01:00.0/ata6`)：白 `+26` / 橙 `+33`
  - `DISK5` (`0000:00:12.0/ata2`，板载内置 SATA)：白 `+29` / 橙 `+34`
  - `STATUS` 橙：`+39`；`LAN` 白：`+40` / 蓝：`+41`
- **Reset 键**：`INT3453:01` pin `31`（低电平有效，默认长按 `5s` 安全恢复有线 DHCP）
- **电源键**：ACPI evdev（`Name="Power Button"`），默认 `1.8s` 防抖

---

## 构建记录

- **v1.0.0**（2026-12-24）：初版 `run-as: package`，`SHA-256` `9273831c5d06474ed983f0b94a73a0dc76aad321bd413a8377b8ec79e654ff6c`（需 SSH 手动部署执行器）。
- **v1.1.0**（2026-12-24）：方案 A 免 SSH 安装即用、自动降权 `nobody` + `NoNewPrivs`、`IT8613E + INT3453:00` 硬件防呆校验、`nmcli` 转义修复、「按键与系统」页重构与图表悬停读数；`dist/lenovo-x1-hw_1.1.0_x86.fpk`（86 KB），`SHA-256` `ac553f7b40dba81050f677af7907c4ac4924c97dbe7a934b87b982ec5d9d0188`。
- **v1.1.1**（2026-12-24）：休眠友好优化，将 `drivetemp` 温度轮询从每 2 秒节流至每 30 秒缓存（减少 15 倍 ATA 查询，降低对机械盘休眠计时的干扰），并更新 `manifest` 仓库链接；`dist/lenovo-x1-hw_1.1.1_x86.fpk`（86 KB），`SHA-256` `0d3da3c3c3a82aa05207e662eb6b4cb195c423bf0aa73d2228ab82d1e5e2a756`。
- **v1.2.0**（2026-12-24）：新增 `wakealarm` 定时开关机（S5 实机验证通过）与双网口 WOL 状态面板、DMI 机型三重校验（`LENOVO / CloudStorage X1 / AMI`）、IT8613E 主板电压（`AVCC3`/`3VSB`/`VBAT` 纽扣电池预警）、Intel RAPL 四域功耗与 CPU 主频、可选风扇 `0 RPM` 静音停转与 `1.5s` 起转助推、PC Speaker 蜂鸣器报警与试响、休眠静默计时与迅雷 20 分钟写入冲突提示；`dist/lenovo-x1-hw_1.2.0_x86.fpk`（95 KB），`SHA-256` `3de5da17af31c9aa590ee35f2168eb4f32d47d2b48b32f9e8e86bb462dbabbe3`。

---

## 开源协议与免责声明

本项目基于 [MIT License](LICENSE) 开源。仅针对**联想 X1 个人云（GeminiLake N4020 + ITE IT8613E）**硬件实测验证，请勿在其他机型上强制运行底层端口脚本。
