<div align="center">
  <img src="assets/app.png" alt="DSH 多档案切换台" width="112">

# DSH 多档案切换台（dsh-profile-switcher）

一个 exe 管住好几个「面」：工作一套、折腾一套，会话和存储互不串味。

[下载](#下载) · [这是什么](#这是什么) · [核心能力](#核心能力) · [快速开始](#快速开始) · [数据在哪](#你的数据在哪)

  <img alt="许可证" src="https://img.shields.io/badge/license-MIT-263146?style=flat-square">
  <img alt="平台" src="https://img.shields.io/badge/platform-Windows%2010%2F11-4b6fff?style=flat-square">
  <img alt="状态" src="https://img.shields.io/badge/status-%E8%87%AA%E7%94%A8%E4%B8%BA%E4%B8%BB-f0a441?style=flat-square">

</div>

![面板](docs/demo.png)

第一次打开（还没有第二面）时，它先让你建一面，并选好要不要把现有数据带过去：

![首次启动](docs/onboard.png)

---

## 目录

| 开始使用 | 功能 | 其他 |
| :--- | :--- | :--- |
| [下载](#下载)
[这是什么](#这是什么)
[快速开始](#快速开始)
[自己打包](#自己打包) | [核心能力](#核心能力)
[你的数据在哪](#你的数据在哪)
[已知限制](#已知限制) | [常见问题](#常见问题)
[开发说明](#开发说明诚实版)
[路线图](docs/ROADMAP.md)
[许可证](#license) |

## 下载

<div align="center">

### ⬇️ [**Windows 桌面版（单文件 exe）**](https://github.com/BM-fs-WEB/profile-switcher/releases/latest)

<a href="https://github.com/BM-fs-WEB/profile-switcher/releases/latest"><img alt="最新发行版" src="https://img.shields.io/github/v/release/BM-fs-WEB/profile-switcher?sort=semver&label=release&color=c8a46a&style=for-the-badge"></a> <a href="https://github.com/BM-fs-WEB/profile-switcher/releases/latest"><img alt="Windows" src="https://img.shields.io/badge/Windows-x64-4b6fff?style=for-the-badge"></a>

| 产物 | 说明 | 下载 |
| :--- | :--- | :--- |
| **单文件 exe** | 约 14 MB，双击即用，无需装 Python | [下载](https://github.com/BM-fs-WEB/profile-switcher/releases/latest/download/dsh-profile-switcher.exe) |
| **文件夹版** | 启动快约 0.6 秒，杀软误报更少 | 用 [另一份 spec](#自己打包) 自己构建 |
| **源码** | `python switcher.py` 直接跑 | 见[快速开始](#从源码跑) |

</div>

> 版本号由 shields.io 实时读取最新 Release，**发版后这一节不用改**。

exe 没有代码签名，SmartScreen 可能拦一下：**更多信息 → 仍要运行**。介意就自己构建。

校验（可选）：`sha256sum dsh-profile-switcher.exe` 应得到
`151153d62a998f196e206906b90774107750eae5fc2aa576370768da1253f58a`（Windows 用 `certutil -hashfile dsh-profile-switcher.exe SHA256`；每版都会变，以对应 Release 说明为准）。

## 这是什么

如果你同时用 DSH 做两件不同的事——比如白天干活、晚上折腾——大概率遇到过这些麻烦：所有档案共用一份会话区，工作和玩乐的对话混在一个列表里；换档案要手动关进程、看端口、翻日志里那串 `?token=`；想单独开一面，又怕动到原来的数据。

这个工具就是干这个的：**每个面一个独立窗口、一份独立会话区，切换就是点一下**。

| 你的情况 | 从这里开始 |
| :--- | :--- |
| 想马上用起来 | [下载单文件 exe](#下载)，双击，选「独占」或「共存」 |
| 已有 DSH，只想给工作单独开一面 | 面板里开新面，走官方空白模板，可选「全搬 / 只搬会话 / 只搬插件 / 什么都不搬」 |
| 原来的档案会话已经混了 | 对那面点「隔离」，把会话和存储指到 `faces/<面>/`，原始数据一个字节不改 |
| 想改热键、端口、托盘、开机自启 | 选择页右上角「设置」抽屉 |

## 核心能力

| 你想做的事 | 切换台怎么做 |
| :--- | :--- |
| 工作生活彻底分开 | 改写档案的 `cordis.patch.yml`，把会话/存储指向 `faces/<面>/`，不改 DSH 代码 |
| 几面同时跑，或只留一面 | 独占模式只留当前面；共存模式各开各的原生窗口 |
| 手上全是 DSH，不想开浏览器 | 一面一个原生窗口（pywebview），切换后自动重启并接管 |
| 开一面全新的 | 走官方空白模板，像刚下载回来一样干净 |
| 改坏了想退回去 | 手动或切换前自动打快照；回滚前先告诉你「存档几个会话、当前几个、哪些会被换下来」 |
| 删东西前想知道多大 | 清历史、删面都先摊出「多少个会话、占多大」，并自动快照，再动手 |
| 误删了又想找回 | 删除一律进回收站 `faces/.removed`，能恢复、能彻底清；攒太大或太久会提醒 |
| 换台机器接着用 | 整面导出成 zip，新机器导入，带上传进度，不覆盖同名面 |
| 看谁在吃内存 | 每面显示内存、CPU、会话数、端口 |
| 出问题想快速定位 | 一键体检：CLI 路径、WebView2、pnpm、端口占用、磁盘 |
| 不想开面板就切换 | 全局热键（可改键）、托盘菜单、开机自启、启动恢复上次的面 |

## 快速开始

### 从源码跑

```bash
python -m pip install pywebview bottle pywin32
python switcher.py
```

不带参数就是默认端口；也可以指定：

```bash
python switcher.py --port 3400 --no-open
python switcher.py --version
```

### 自己打包

```bash
python -m pip install pyinstaller
python -m PyInstaller build/dsh-profile-switcher.spec --distpath dist --workpath build\dsh-profile-switcher --noconfirm
```

想要「一个文件夹」而不是单文件（启动快约 0.6 秒、杀软误报更少），用另一份 spec：

```bash
python -m PyInstaller build/dsh-profile-switcher-dir.spec --distpath dist-dir --workpath build\dsh-profile-switcher-dir --noconfirm
```

### 跑回归

```bash
# 全链路数据生命周期（建面/隔离/快照/清历史/回滚/导出导入），只碰临时目录
python test_e2e.py

# 切换逻辑打桩；脚本会自己把配置指到临时目录，不会动你的真配置
python test_switch_logic.py
```

### 运行环境

- Windows 10/11，需要 WebView2。Win11 自带；Win10 没装时会自动退回用默认浏览器打开面板。
- 默认端口 `3400`，只监听 `127.0.0.1`。

## 你的数据在哪

| 东西 | 位置 |
|---|---|
| 切换台配置 | `%APPDATA%\dsh-profile-switcher\config.json` |
| 运行日志 | `%APPDATA%\dsh-profile-switcher\logs\switcher.log` |
| 每面数据 | `$DSH_HOME\faces\<面名>\`（会话、存储、工作区） |
| 快照 | `$DSH_HOME\faces\.snapshots\` |
| 回收站 | `$DSH_HOME\faces\.removed\` |
| 共用区 | `$DSH_HOME\sessions`、`$DSH_HOME\storages`（**切换台从不修改**） |

- 配置写坏会自动尝试 `.bak`，还失败就把坏文件另存一份再回默认值，不会静默重置。
- 全程不联网、不上传任何东西；HTTP 只绑定 `127.0.0.1`，并拒绝其它网页发来的跨站请求。

## 已知限制

- 只支持 Windows（用到了 Win32 的托盘、热键、DPI、进程枚举）。
- `desktop` 档案归 DSH 桌面端自己管，切换台不删、也拿不到它的访问 token。
- 隔离依赖 DSH 的 `cordis.patch.yml` 结构；DSH 哪天改了字段，隔离可能失效（面板会显示「未隔离」）。
- 本地 API 没有账号体系，本机其它程序也能调用（只监听回环，跨站请求已拦）。
- 未签名 exe 可能被杀软误报，可自行构建或用 onedir 那份 spec。

## 常见问题

- **点「设置」没反应 / 界面是旧的**：重启面板。静态资源已加 `no-store`，旧版本留下的缓存清一次就好。
- **切换后停在鉴权页**：这面的进程重启过，token 失效。回面板点一次「启动」。
- **端口被占**：启动失败会直接提示端口冲突，点「换个端口」即可。
- **会话列表是空的**：这一面还没隔离，看的是共用区；点「隔离」后才会用自己那份。
- **连点两下没反应，只提示「正在进行」**：这是故意的。启停、切换、清历史、回滚、导入同一时刻只放一个进来，避免把两份进程同时拉起来。

## 开发说明（诚实版）

- 这个项目是 **AI 辅助 + 自己用为主** 做出来的：需求、验收、实机测试是作者在做，代码大量由 AI 生成，然后逐条跑通、逐条验证。
- 所以它更像「一个人认真打磨过的自用工具」，不是企业级产品：边角可能有 bug，更新也不一定有固定节奏。
- 但数据安全这块是较真的：删除一律归档、清历史先快照、复制不动的原始数据一个字节不改，`test_e2e.py` 就是把这些行为钉住的回归网。
- 代码结构很朴素：`switcher.py` 单文件（后端 + 内联前端 + 样式），没有构建链；改完直接跑。

欢迎 issue 和 PR，尤其是「你的 DSH 版本上隔离失效了」这类具体反馈。

## License

[MIT](LICENSE) © 2026 北墨繁殇
