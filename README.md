# DSH 多档案切换台（dsh-profile-switcher）

给 DeepSeek Harness 用户的多档案切换器：一个 exe 管住好几个「面」，工作一套、折腾一套，会话和数据互不串味。

![面板](docs/demo.png)

第一次打开（还没有第二面）时，它先让你建一面，并选好要不要把现有数据带过去：

![首次启动](docs/onboard.png)

## 这是什么，给谁用

如果你同时用 DSH 做两件不同的事——比如白天干活、晚上折腾——大概率遇到过这些麻烦：

- 所有档案共用一份会话区，工作和玩乐的对话混在一个列表里；
- 换档案要手动关进程、看端口、翻日志里那串 `?token=`；
- 想给「养鱼」单独开一面，又怕动到原来的数据。

这个工具就是干这个的：**每个面一个独立窗口、一份独立会话区，切换就是点一下**。

## 功能

- **独占 / 共存双模式**：独占时只留当前这面，共存时几面同时跑、各开各的窗口。
- **一面一个原生窗口**：切换后自动重启并接管窗口，不依赖浏览器标签页。
- **会话与存储隔离**：通过改写档案的 `cordis.patch.yml` 把会话/存储指向 `faces/<面>/`，不改 DSH 代码。
- **开新面就是全新安装**：走官方空白模板，可选「全搬 / 只搬会话 / 只搬插件 / 什么都不搬」。
- **快照与回滚**：手动或切换前自动打包；回滚前先告诉你「存档几个会话、当前几个、哪些会被换下来」。
- **清历史 / 删面都有数**：先摊出「多少个会话、占多大」，先自动快照再动手，旧数据一律归档到回收站。
- **回收站**：删除的东西不消失，能恢复、能彻底清；攒太大或太久在选择页提醒一句。
- **完整包导出/导入**：把一整个面打包成 zip，换机器接着用；导入有上传进度、不覆盖同名面。
- **每面资源占用 + 一键体检**：内存、CPU、会话数、端口；CLI 路径、WebView2、pnpm、端口占用、磁盘一次查完。
- **其他**：托盘与全局热键（可改键）、每面一个颜色标记、窗口位置记忆、开机自启、启动恢复上次的面、高分屏 DPI 感知。

## 快速开始

### 方式一：下载 exe（Windows 10/11）

1. 直接下载：[dsh-profile-switcher.exe](https://github.com/BM-fs-WEB/profile-switcher/releases/latest/download/dsh-profile-switcher.exe)（约 14 MB，单文件）；
2. 双击运行，第一次会让你选「独占」还是「共存」；
3. 面板里点「启动」或「切换到此」。

说明：

- 需要 WebView2。Win11 自带；Win10 没装时会自动退回用默认浏览器打开面板。
- exe 没有代码签名，SmartScreen 可能拦一下：**更多信息 → 仍要运行**。介意的话按下面自己构建。
- 默认端口 `3400`，只监听 `127.0.0.1`。
- 校验（可选）：`sha256sum dsh-profile-switcher.exe` 应得到
  `187a6ef7ca0e9746eb1055f271d829d1bf5f4158ea7865990e8cfa4c585cd41e`（Windows 用 `certutil -hashfile dsh-profile-switcher.exe SHA256`；每版都会变，以对应 Release 说明为准）。

### 方式二：从源码跑

```bash
python -m pip install pywebview bottle pywin32
python switcher.py
```

不带参数就是默认端口；也可以指定：

```bash
python switcher.py --port 3400 --no-open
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

# 切换逻辑打桩（必须把配置指到临时文件，别动真配置）
set DSH_SWITCHER_CONFIG=%TEMP%\dsh-cfg\config.json
python test_switch_logic.py
# PowerShell 里换成：$env:DSH_SWITCHER_CONFIG="$env:TEMP\dsh-cfg\config.json"
```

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

## 开发说明（诚实版）

- 这个项目是 **AI 辅助 + 自己用为主** 做出来的：需求、验收、实机测试是作者在做，代码大量由 AI 生成，然后逐条跑通、逐条验证。
- 所以它更像「一个人认真打磨过的自用工具」，不是企业级产品：边角可能有 bug，更新也不一定有固定节奏。
- 但数据安全这块是较真的：删除一律归档、清历史先快照、复制不动的原始数据一个字节不改，`test_e2e.py` 就是把这些行为钉住的回归网。
- 代码结构很朴素：`switcher.py` 单文件（后端 + 内联前端 + 样式），没有构建链；改完直接跑。

欢迎 issue 和 PR，尤其是「你的 DSH 版本上隔离失效了」这类具体反馈。

## License

[MIT](LICENSE)
