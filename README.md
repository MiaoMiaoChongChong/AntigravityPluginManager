# Antigravity 外部插件管理器 (Antigravity Plugin Manager)

一款面向 Windows 用户的独立桌面 GUI 软件，用于管理 **Antigravity** 的代理/汉化客户端修复、外部 GitHub 插件/Skill/脚本导入、外部 JSON 推荐清单订阅以及全局/项目 `GEMINI.md` 规则备份与切换。

## 核心功能

1. **内置核心客户端补丁（仅保留代理与汉化）**
   - **代理补丁（`yuaotian/antigravity-proxy`）**：自动拉取最新 Release、校验 `SHA256SUMS.txt`、探测本机可用 SOCKS5 代理端口并部署 `version.dll` 与 `config.json`。
   - **中文汉化（`antigravity-cn-community/Antigravity-Chinese-Localization`）**：内置纯 Python ASAR 版本解析器，自动匹配当前客户端版本拉取 `app.asar.ready`，版本不匹配时自动跳过防白屏；支持一键还原纯净原版 `app.asar`。
   - **一键修复与重启**：支持“仅预检（不关闭客户端）”和按勾选部署并重启 Antigravity，操作前自动做 SHA256 备份，全程不改动用户规则。

2. **可导入的外部 JSON 推荐插件清单**
   - 软件本身不捆绑第三方功能插件，用户可通过 **远程 JSON / GitHub 链接** 或 **本地 `.json` 文件** 导入任意社区推荐清单，随时刷新或移除订阅，并按需检视或一键安装其中条目。
   - 清单格式示例见仓库根目录的 [`catalog.example.json`](./catalog.example.json)。

3. **免 Git 导入任意 GitHub 插件 / Skill / 规则 / 脚本**
   - 直接输入 `https://github.com/owner/repo`、`owner/repo`、分支子目录或单个文件链接，通过 HTTPS 下载 ZIP 并防 zip-slip 解压，自动识别 `plugin.json` 原生插件、`SKILL.md` 独立技能、`.md` 规则文件与脚本仓库，内置实时关键词搜索框与多选安装，并自动纳入后续一键检查更新。

4. **纯净事务化规则预设管理（`GEMINI.md`）**
   - 不预置任何第三方规则，完全由用户从本地 `.md` 或 GitHub 自行导入。
   - 支持 **全局** 与 **项目** 两种作用域，保留个人自定义规则，每次变更前自动生成 SHA256 快照备份，支持一键恢复默认、回滚上次或恢复首次备份。

5. **已装原生插件总览**
   - 实时扫描 `%USERPROFILE%\.gemini\config\plugins`，查看每个插件的 `skills` / `agents` / `rules` / `hooks` / `mcp` / `sidecars` 结构，支持打开目录与安全卸载外部插件（不触碰 Antigravity 的 `config.json`）。

## 外部 JSON 插件清单格式

```json
{
  "schemaVersion": 1,
  "id": "my-catalog",
  "name": "我的 Antigravity 插件清单",
  "description": "可选描述",
  "plugins": [
    {
      "id": "example-plugin",
      "name": "示例插件",
      "repo": "owner/repo",
      "branch": "main",
      "path": "",
      "target_name": "example-plugin",
      "kind": "auto",
      "author": "Author",
      "description": "插件说明",
      "tags": ["原生插件"]
    }
  ]
}
```

- `kind` 支持：`auto`（自动解析仓库）、`native_plugin`、`skill`、`rule`、`script_repo`。

## 使用方法

- **发布版**：从 GitHub Releases 下载 `AntigravityPluginManager.exe`，双击直接运行（依赖 Windows 10/11 内置 Edge WebView2 Runtime，无需安装 Python 或 Git）。
- **便携模式**：可附加 `--data-dir <目录>` 参数指定配置、备份与日志存放位置（默认在 `%LOCALAPPDATA%\AntigravityPluginManager\`）。

## 从源码运行与打包

```powershell
# 1. 安装依赖（Python 3.12）
python -m pip install -r requirements.txt

# 2. 源码模式直接启动 GUI
python main.py

# 3. 编译单文件可执行程序（输出到 dist\AntigravityPluginManager.exe）
.\build.bat
```
