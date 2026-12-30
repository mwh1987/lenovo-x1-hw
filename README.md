# 联想 X1 硬件助手 (`lenovo-x1-hw`)

专为**联想 X1 个人云（GeminiLake N4020 + ITE IT8613E）**设计的飞牛 fnOS 原生 `.fpk` 应用。

- **免 SSH，安装即用**：应用中心安装即可自动完成硬件自检与底层守护部署；覆盖升级自动同步新版执行器并保留配置；卸载应用自动清理服务并恢复风扇默认转速
- **安全纵深防护**：内置 `DMI (LENOVO / CloudStorage X1 / AMI)` + `IT8613E (0x8613)` + `INT3453:00` 硬件防呆校验；接入**飞牛统一网关 Unix Socket (`app.sock`)**，**零 TCP 端口**，通过 FD 传递使 Web 服务永久降权至 `nobody:nogroup` + `NoNewPrivs`（Socket `0660 nobody:www-data`）并校验 `X-Trim-Isadmin`
- **零外部依赖、零唤醒休眠盘**：纯 Python 3 标准库 + 原生 HTML/CSS/JS；休眠检测使用 `hdparm -C`，`drivetemp` 30 秒节流缓存，60 点趋势仅存内存环形缓冲区

---

## 界面预览（v1.8.3 实机数据 · 深色 / 浅色双主题）

| 总览面板 · 深色（仿真前面板 · 细化温频 · 估算电费 · 唤醒追踪） | 总览面板 · 浅色（自动跟随系统 / 手动切换） |
| :---: | :---: |
| ![总览面板（深色）](docs/screenshots/overview.png) | ![总览面板（浅色）](docs/screenshots/overview-light.png) |

| 声光与告警（飞牛日志按级别触发 · 单击消警 · 锁存告警） | 风扇温控（手动定速 · PWM–RPM 一键实机标定） |
| :---: | :---: |
| ![声光与告警](docs/screenshots/leds.png) | ![风扇温控](docs/screenshots/fan.png) |

| 电源与唤醒（wakealarm · 1000M WOL · 双系统 BootNext） | 内存与系统（zram 压缩管理 · Top 10 Swap · 备份） |
| :---: | :---: |
| ![电源与唤醒](docs/screenshots/power.png) | ![内存与系统](docs/screenshots/system.png) |

*(注：截图中网口 MAC 地址已脱敏处理。)*

---

## 用户安装说明（发给同款 X1 用户）

1. 前往本仓库 [Releases 页面](https://github.com/mwh1987/lenovo-x1-hw/releases/latest) 下载 `lenovo-x1-hw_1.8.4_x86.fpk`（可选核对 `.sha256` 校验文件；要求飞牛 fnOS `>= 1.1.3100` 以支持统一网关）。
2. 打开飞牛 **应用中心 → 手动安装**，上传该 `.fpk`。
3. 安装时飞牛会提示「第三方未签名应用」及「高权限（root）运行」确认，点击继续即可（应用会在安装前自动校验 `IT8613E` + `INT3453:00`，非联想 X1 机型会被安全拒绝）。
4. 完成后直接从桌面打开 **「X1 硬件助手」** 使用，**无需 SSH 执行任何命令**。

> **小提示**：
> - 在应用中心「停用」本应用仅关闭 Web 界面，后台风扇温控与灯控仍继续保护硬件；「卸载」应用时将自动移除服务并恢复风扇默认转速。
> - **定时开机与远程唤醒（WOL）BIOS 检查**：若 S5 关机后无法定时开机或魔术包唤醒，请进入 BIOS 将 **`Wake Up Event By`** 设为 **`[OS]`**（由操作系统接管 RTC `wakealarm` 与网卡唤醒），并确认开启 **WOL / Wake On LAN / PME**；首次启用定时开关机前建议先点击页面内「测试 +120s 闹钟」并实测关机自启一次。

---

## 目录结构

```text
lenovo-x1-hw/
├── build.sh                  # 一键校验 + API 冒烟测试 + 打包 + 生成 SHA-256
├── README.md                 # 使用与构建说明
├── .gitignore
└── dist/
│   └── lenovo-x1-hw_1.8.2_x86.fpk
└── fpk/
    ├── manifest              # 元数据（版本号、os_min_version=1.1.3100）
    ├── ICON.PNG / ICON_256.PNG
    ├── config/
    │   ├── privilege         # run-as: root（lifecycle 托管 + API 自动降权 nobody）
    │   └── resource
    ├── cmd/
    │   ├── install_init      # 安装前硬件兼容预检（--probe）
    │   ├── install_callback  # 自动部署执行器并授权数据目录给 nobody
    │   ├── upgrade_callback  # 自动升级执行器并保留配置
    │   ├── uninstall_init    # 自动清理服务、恢复风扇默认转速与电源键行为
    │   └── main              # 绑定 app.sock (0660 nobody:www-data) 并 FD 传递 exec setpriv
    └── app/
        ├── src/
        │   ├── x1hw_executor.py  # Root 硬件执行器（含硬件防呆、低速助推与单灯自检）
        │   └── x1hw_server.py    # 统一网关 Unix Socket 静态资源与 API 后端（nobody）
        └── ui/
            ├── config            # 飞牛统一网关入口（gatewayPrefix + gatewaySocket）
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
  dist/lenovo-x1-hw_1.8.2_x86.fpk \
  <user>@<nas-ip>:/vol1/1000/lenovo-x1-hw_1.8.2_x86.fpk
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
- **v1.3.0**（2026-12-24）：接入飞牛统一网关 Unix Socket（`/app/lenovo-x1-hw/` + `app.sock`，零 TCP 端口，`0660 nobody:www-data`，FD 传递永久降权 `nobody:nogroup + NoNewPrivs`，补齐 `control.accessPerm: "readonly"`）；实测放宽风扇最低非零 PWM 至 `20` 并启用通用 `PWM 75 / 1.5s` 起转助推（静音预设 `PWM 40 ≈ 470 RPM`）；重构极简单行顶栏、浅/深/自动双主题、5 盘位立面抽屉、电压标尺条与 RAPL 功耗进度条、双风扇动态旋转图标与默认折叠曲线表、单灯 `3/5/10s` 自检矩阵及 `300–3000 Hz` 蜂鸣器频率滑块；`dist/lenovo-x1-hw_1.3.0_x86.fpk`（103 KB），`SHA-256` `f89bf0e63ecb00dfd751575272fa744c43944bb20f1dcac81c4e2490d467912b`。
- **v1.3.1**（2026-12-24）：新增 `STATUS` 状态灯分级告警（散热紧急橙快闪、RAID 降级橙慢闪、定时关机前 2 分钟白灯硬件闪烁、可选 `VBAT` 电池偏低仅日间橙常亮）；升级多音调异步蜂鸣器与声光联动（Reset 恢复 DHCP 成败音、RAID 降级边沿双滴、关机前 10s 轻柔双低音、寻盘定位确认滴，支持夜间静音时段保护与紧急告警例外开关）；高温告警增加迟滞防抖（连续 2 周期 + `3°C` 回差）；修复短时 `led_test` 倒计时徽标延迟刷新（交互操作即时发布状态）；「电源与唤醒」页与 README 补充 BIOS `Wake Up Event By [OS]` 与 WOL 检查提示；`dist/lenovo-x1-hw_1.3.1_x86.fpk`（107 KB），`SHA-256` `985660416985ca08ea253f48516164eb7dfb2ef9e558195e45733246364fe0dc`。
- **v1.4.0**（2026-12-24）：新增**零入侵只读 `journald` 系统日志声光联动**（路线 1，`journalctl -f -n 0 -o json`，不碰飞牛私有数据库、零额外磁盘 IO）：实时识别存储 I/O 与 ATA/EXT4/BTRFS/MD 异常、OOM/MCE 硬件错误（`STATUS` 橙快闪 + 报警音）、关键核心服务失败（严格白名单，跳过 `nut-server` / `trim_miniscreen` / `trim_wayland`，`STATUS` 橙慢闪 + 双滴）及 `120s` 滑窗 SSH 爆破尝试（`LAN` 蓝快闪提醒，默认静音）；带防自环保护、演练测试按钮与一键清除告警；`dist/lenovo-x1-hw_1.4.0_x86.fpk`（112 KB），`SHA-256` `da783ba0a6a326cac4c958b2c39d99e5f90c929e3e3e445becae359284a05b85`。
- **v1.5.0**（2026-12-24）：**统一「声光策略总线」与 5 栏彻底统筹**。汇合 3 路采集源（硬件状态机 + 只读 `journald` + **只读短连接飞牛 `eventlogger_service/logger_data.db3`**，启动跳过历史旧账、升级改表结构自动静默降级，覆盖 `DiskWarning` / `StorageBroken` / `DISK_IO_ERR` / `APP_CRASH` / `LoginFail` / 可选 `CPU_USAGE_ALARM`）；**默认「锁存告警直到手动确认清除」**（另可选 `1h` / `仅记录不占灯`），告别无人值守场景下无意义的短闪烁；所有灯光、声音、夜间静默、规则矩阵与诊断自测（默认折叠）收拢至 **「声光与告警」** 栏，**「按键与系统」** 彻底瘦身仅管按键参数、高温阈值、系统信息与备份；总览页顶部新增统一活动/锁存告警横幅与一键确认清除；`dist/lenovo-x1-hw_1.5.0_x86.fpk`（117 KB），`SHA-256` `079fa4b9f8e3b0b61c85f405add5cda145bfcf179a9e4113b6cace6f71eb3e5f`。
- **v1.6.0**（2026-12-24）：**轻量 `zram` 内存压缩监测与安全管理 + 按键设置整合**。① 第 5 栏更名为 **「内存与系统」**，新增全宽 **「内存与 zram 压缩管理」** 卡片：每 30 秒零唤醒只读采集物理可用内存、`/dev/zram0` 与 SSD `/swapfile` 分离占用、压缩比、净节省内存、`same_pages`、PSI 内存压力、`oom_kill`、`zswap` 冲突状态及默认折叠的 **Top 10 Swap 进程排行**；② 提供免 `swapoff` 实时调节并持久化 `vm.swappiness`（`0–200`），以及按内核可用算法（`comp_algorithm`）安全启停/配置 `zram0` 容量与算法（强制执行 `MemAvailable > zram已用 + 128 MiB` 防 OOM 门禁，平滑复用 `lenovo-x1-zram.service`，**卸载插件不删除/不停用用户 zram**）；③ 将 **「物理按键与告警阈值」** 整合进 **「声光与告警」** 栏；`dist/lenovo-x1-hw_1.6.0_x86.fpk`（126 KB），`SHA-256` `254dd70388d7a5422c3ed4235d08819a7144ed34ea81206431b2bd63f04896e9`。
- **v1.6.1**（2026-12-25）：**`zram_apply` 异步化 + 浅色/窄屏布局复核修复**。① 将 `zram_apply` 改为后台守护线程执行（带互斥锁防并发与 `busy` 状态上报），`swapoff`/重建期间绝不阻塞前面板心跳灯、按键轮询与风扇温控，完成后立即推送状态；② 前端增加「后台应用中...」状态徽标并禁用操作按钮防连点；③ 复核浅色主题与 `390px` 手机窄屏布局，修复窄屏顶栏第 5 栏裁切与 Top 10 Swap 进度条过窄问题；`dist/lenovo-x1-hw_1.6.1_x86.fpk`（126 KB），`SHA-256` `4fa8c4b3b6013fc70e0ee3a09ae677f52b19cede7f1a38c48119122f896ef9d9`。
- **v1.7.0**（2026-12-25）：**实机仿真前面板升级**（致谢 [chs72/lenovo-x1-hw](https://github.com/chs72/lenovo-x1-hw) MIT 素材）。① 采用透明背景正面渲染图 `chassis.webp`（61 KB）+ 等比锁定百分比热区与底部 7 颗真实灯孔（`STATUS / LAN / DISK1–5`）+ 可点击电源灯条；② 完整保留并联动单盘休眠心跳闪烁、定位橙灯脉冲、单灯自检、`STATUS` 分级告警与盘位抽屉；③ 采用深色展台底座适配浅/深双主题，兼容 `390px` 手机窄屏；`dist/lenovo-x1-hw_1.7.0_x86.fpk`（188 KB），`SHA-256` `e744732b4fc788669c283927024395bf083445352a00ea91d5854a5b64e34091`。
- **v1.8.0**（2026-12-25）：**8 项实机高实用度功能集成**。① 新增 **「硬盘唤醒元凶追踪器」**（基于 `/proc/diskstats` 与 `/proc/*/io` 增量记录唤醒时间线，同时移除迅雷单独检测与提示）；② 新增 **「风扇 PWM–RPM 一键实机标定」**（后台异步扫描 `100 → 0` 实测最低稳转并推荐静音下限，实测 `PWM 20 ≈ 252/228 RPM`）；③ 新增 **「风扇手动定速滑块」**（`0–255`，持续高温自动拉升 `255` 防过热）；④ 新增 **「24h 休眠率统计 & 估算整机功耗/月度电费」**（支持自定义基础功耗、硬盘功耗与电价，低频持久化防丢）；⑤ 新增 **「分核 Core 0/1、iGPU 核显与主板细化温度及主频」**；⑥ 新增 **「1000M/100M 网口链路速率」** 展示（`100M` 自动琥珀预警）；⑦ 新增 **「UEFI 双系统引导切换」**（自动探测，单系统自动隐藏，兼容 `efibootmgr 17` 清除 `BootNext`  bug）；⑧ 新增 **「电源键双击」** 消警 / 切临时强冷 / 切灯（保留防抖过滤 ACPI 回弹）；`dist/lenovo-x1-hw_1.8.0_x86.fpk`（200 KB），`SHA-256` `5ccaf85bdd21f69fbb213281a85638133824d8bc03ef594607d04e790169f701`。
- **v1.8.1**（2026-12-25）：**紧急修复电源键短按/双击误过滤 bug**。GeminiLake ACPI Power Button 在同一微秒上报 `press/release`（`held ≈ 0ms`），修复 `v1.8.0` 中 `0.04s` 最小按下时长与 `0.08s` 间隔判断误丢弃点击的问题；`dist/lenovo-x1-hw_1.8.1_x86.fpk`（200 KB），`SHA-256` `b2f696b5d06f522a4e37d464b935de93ba8d06c20045face73df6447255b43f8`。
- **v1.8.2**（2026-12-25）：**电源键交互优化为「有告警时单击优先消警」**。实机抓包确认 X1 GeminiLake ACPI 电源键每次按键会固定间隔 `1.008s` 上报一对合成 `down+up` 脉冲（`held ≈ 34–54µs`），无法可靠区分快速双击；现改为有锁存告警时单击电源键直接确认清除并响成功音（不熄灯），无告警时仍单击切灯，`1.8s` 防抖稳稳吞掉 `1.008s` 镜像脉冲；`dist/lenovo-x1-hw_1.8.2_x86.fpk`（200 KB），`SHA-256` `271bf0f5a7e272eb08863ec4e6bb1e26aa80aafc4aeb0e7ca11ac2165667dd2a`。
- **v1.8.3**（2026-12-25）：**极简告警总线重构**。① 彻底移除 `journald` 日志监听（常驻 `journalctl -f` 子进程、正则匹配及前端开关/规则行），避免 `nmbd.service` 等系统噪音误报；② 飞牛事件日志统一改为**按 `loglevel` 级别触发**（`0` 普通不报警、`2` 警告慢闪、`≥ 3` 错误快闪，可选勾选 `包含 lvl=1 提醒`），无需维护事件白名单，天然兼容未来飞牛新增事件；③ 顶层导出 `security_alert_active`，精简更新「声光与告警」与「内存与系统」README 实机截图；`dist/lenovo-x1-hw_1.8.3_x86.fpk`（196 KB），`SHA-256` `a25d96efc7c09c6f5307ae1c584952291bd41a6766a012b92e7cc8689ec816f6`。
- **v1.8.4**（2026-12-29）：**硬盘告警联动对应盘位黄灯**。自动解析飞牛事件日志中的硬盘设备名（兼容 `storage/DiskWarning` 的 `disk` 字段与 `trim.sysdiag/DISK_IO_ERR` 的 `data.DEV` 字段），按 `分类:设备名` 独立锁存（多盘同时告警互不覆盖），实时点亮对应物理盘位黄/橙灯慢闪并与仿真前面板同步；单击物理电源键消警或网页确认清除后自动恢复。新增「硬盘告警联动盘位黄灯」开关（默认开）；`dist/lenovo-x1-hw_1.8.4_x86.fpk`（197 KB），`SHA-256` `8e3b32ad27cadddff0d3d626bd0658c82fe31033e7744600bbe15d4c1183c960`。

---

## 开源协议与免责声明

本项目基于 [MIT License](LICENSE) 开源。仅针对**联想 X1 个人云（GeminiLake N4020 + ITE IT8613E）**硬件实测验证，请勿在其他机型上强制运行底层端口脚本。

### 致谢
- 前面板正面渲染素材 `fpk/app/ui/images/chassis.webp` 与百分比热区坐标源自 [chs72/lenovo-x1-hw](https://github.com/chs72/lenovo-x1-hw)（MIT License），详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
