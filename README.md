# MIIT Gonggao Unified Pipeline

统一后的工信部公告抓取、附件下载、附件转 Markdown、全文检索与结构化入库项目。

## 目标栏目

内置两个站点配置，通过环境变量 `MIIT_SITE` 选择：

| key | 栏目 | URL |
| --- | --- | --- |
| `gonggao` | 政策文件 / 文件发布 / 公告 | `https://www.miit.gov.cn/zwgk/zcwj/wjfb/gg/index.html` |
| `zbys` | 装备工业一司 / 文件发布 | `https://www.miit.gov.cn/jgsj/zbys/wjfb/index.html` |

默认是 `gonggao`。两个栏目使用同一个 jpaas 列表 API、文章解析、附件下载、附件提取和 SQLite catalog，只在配置层区分栏目参数。

## 项目结构

```text
miit_pipeline/          # 统一抓取、解析、下载、SQLite/FTS、搜索、报告 CLI
convert_to_markdown.py  # data/<site>/docs -> data/<site>/markdown
format_md.py            # Markdown 格式清洗
rename_files.py         # 历史 MD 文件批次命名标准化
ingest_db.py            # 车辆公告 Markdown 表格 -> SQLite 结构化库
ingest_pg.py            # 同一解析逻辑 -> PostgreSQL COPY 高速入库
china_geo.py            # 地址省市解析辅助
data/<site>/            # 运行期数据，已加入 .gitignore/.aiignore
backup/legacy_projects/ # 合并前旧项目与历史输入输出备份
```

## 安装

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

`.doc`、`.wps`、`.xls`、`.rtf` 转换需要 LibreOffice。可用 `MIIT_SOFFICE=/path/to/soffice` 指定路径。

## 常用命令

```bash
# 查看内置栏目
python -m miit_pipeline sites

# 默认抓公告栏目：列表页、文章页、附件，并提取新附件 Markdown
python -m miit_pipeline update

# 抓装备工业一司栏目
MIIT_SITE=zbys python -m miit_pipeline update --full

# 只转换已下载附件，不访问网络
python convert_to_markdown.py

# 搜索标题和正文
python -m miit_pipeline search-titles "第406批"

# 搜索附件提取内容
python -m miit_pipeline search-docs "纯电动客车"

# 统计与磁盘/数据库一致性报告
python -m miit_pipeline stats
python -m miit_pipeline report

# 车辆公告附件 Markdown 进一步结构化入库
python ingest_db.py --rebuild
python ingest_pg.py --dbname miit
```

## 数据流

1. `listing.py` 抓取并保存全部列表页到 `data/<site>/listings/`。
2. `article.py` 抓取文章 HTML，解析标题、日期、正文、附件链接。
3. `attachments.py` 下载附件到 `data/<site>/docs/`，并记录 sha256。
4. `convert_to_markdown.py` 将附件内容提取到 `data/<site>/markdown/`。
5. `db.py` 写入 `data/<site>/miit.sqlite`，含 announcements、attachments、extracted 与 FTS5 索引。
6. `ingest_db.py` / `ingest_pg.py` 可把车辆公告附件 Markdown 的表格进一步解析成企业、批次、地址等结构化表。

## 备份与忽略

旧项目和历史输入输出已移动到 `backup/legacy_projects/`。运行期目录、数据库、日志、虚拟环境、缓存和备份目录已写入 `.gitignore` 与 `.aiignore`，避免后续模型或 Git 误读大体量输入输出文件。




1. 为什么装备一司不同时抓取？
  
  当前设计是单站点模式——config.py 在模块加载时读取 MIIT_SITE 环境变量，确定唯一的活跃站点。所有路径（DATA_DIR、DB_PATH 等）和 API 参数都绑定到这一个站点。要抓两个栏目，需要运行两次：
  
  python -m miit_pipeline update                    # 默认 gonggao
  MIIT_SITE=zbys python -m miit_pipeline update     # 装备一司
  
  这是有意为之的——两个栏目数据量和更新频率不同，分开运行更灵活，也避免一次失败影响另一个。
  
  ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  
  2. .env 文件如何使用
  
  你已经有了 .env 文件，内容是 MIIT_SITE=zbys。但项目代码目前没有自动加载 .env——它只读 os.environ。
  
  有两种方式让 .env 生效：
  
  方式 A：Shell 手动 source（无需改代码）
  
  export $(cat .env | xargs)
  python -m miit_pipeline update
  
  方式 B：代码中加载 python-dotenv（推荐）
  
  这样运行时自动读取 .env，无需手动 export。
  
  ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  
  3. 在项目中集成 .env 自动加载
  
  我来加上 python-dotenv 支持：
● Shell cd /data/users/uber/Documents/miit_gonggao && pip install python-dotenv -q 2>&1 | tail -3
● Write /data/users/uber/Documents/miit_gonggao/miit_pipeline/config.py
  added 5 lines, removed 1 line at L10 in config.py
    10   import logging
    11   import os
    12   import re
    13   import shutil
    14   from dataclasses import dataclass
    15   from pathlib import Path
    16-  from typing import Mapping                                                                                                                                                                                       
    16+  from typing import Mapping                                                                                                                                                                                       
    17+                                                                                                                                                                                                                   
    18+  from dotenv import load_dotenv                                                                                                                                                                                   
    19+                                                                                                                                                                                                                   
    20+  load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)                                                                                                                                     
● Write /data/users/uber/Documents/miit_gonggao/requirements.txt
  added 2 lines, removed 1 line in requirements.txt
     1   requests>=2.31
     2   beautifulsoup4>=4.12
     3   lxml>=4.9
     4   mammoth>=1.6
     5   pymupdf>=1.24
     6   openpyxl>=3.1
     7-  psycopg2-binary>=2.9                                                                                                                                                                                             
     7+  psycopg2-binary>=2.9                                                                                                                                                                                             
     8+  python-dotenv>=1.0                                                                                                                                                                                               
● Shell cd /data/users/uber/Documents/miit_gonggao && unset MIIT_SITE && python -c "from miit_pipeline.config import SITE; print(f'loaded from .env: MIIT_SITE={SITE.key}')"

  生效了。验证环境变量优先级（显式设置 > .env）：
● Shell cd /data/users/uber/Documents/miit_gonggao && MIIT_SITE=gonggao python -c "from miit_pipeline.config import SITE; print(f'MIIT_SITE={SITE.key}')"
    MIIT_SITE=gonggao
    

  一切正常。总结：
  
  ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
  
  已完成的修改：
  
  1. config.py — 加入 from dotenv import load_dotenv + load_dotenv(..., override=False)
  2. requirements.txt — 加入 python-dotenv>=1.0
  
  使用方式：
  
  编辑项目根目录的 .env 文件设置默认配置：
  
  MIIT_SITE=zbys
  MIIT_SOFFICE=/usr/bin/soffice
  
  - .env 中的值作为默认值，不会覆盖已显式设置的环境变量（override=False）
  - 命令行临时切换仍然有效：MIIT_SITE=gonggao python -m miit_pipeline update
  
  关于同时抓两个栏目——如果你想一条命令抓完两个，可以写个简单脚本或 alias：
  
  python -m miit_pipeline update && MIIT_SITE=zbys python -m miit_pipeline update

▸ Credits: 0.67 • Time: 53s# miit_gonggao
