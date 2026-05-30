# ✨ Glitter Journal — 闪亮日记本

一款基于浏览器的在线日记本应用，支持贴纸、胶带、文字块、图片贴纸、链接预览卡片、分享与导出功能。

## 功能特色

- 中英文双语界面切换
- 可拖拽的笔记本元素（文字块、贴纸、胶带、图片）
- 链接预览卡片，保存网页链接到日记
- 当前页面导出为 PNG 或 PDF
- 日记链接分享，数据持久化存储（SQLite）
- 轻量级 `/admin` 管理页面（Basic Auth 保护）
- 移动端友好布局

## 本地运行

```bash
git clone https://github.com/LZJA/glitter-journal.git
cd glitter-journal
cp .env.example .env
# 编辑 .env，设置管理员账号密码
python3 serve.py
```

打开浏览器访问：[http://127.0.0.1:8010](http://127.0.0.1:8010)

### 环境变量说明（`.env`）

```dotenv
ADMIN_USERNAME=admin
ADMIN_PASSWORD=change-me
```

## 部署到 Fly.io

项目已内置 Dockerfile 和 fly.toml，可直接部署：

```bash
fly launch --no-deploy
fly secrets set ADMIN_PASSWORD='your-password'
fly deploy
```

## 项目结构

| 文件 | 说明 |
|------|------|
| `index.html` | 应用主界面 |
| `style.css` | 样式与响应式布局 |
| `app.js` | 客户端逻辑、状态管理、国际化 |
| `serve.py` | Python 后端：静态服务 + API + SQLite |
| `admin.html` | 管理后台界面 |
| `Dockerfile` | 容器构建文件 |
| `fly.toml` | Fly.io 部署配置 |
| `.env.example` | 环境变量模板 |

## 注意事项

- `.env` 和 `journal_app.db` 已在 `.gitignore` 中排除，不会上传
- 图片数据存储在客户端 IndexedDB 中
