# 精读 · English Reader

一个跑在手机本机的英文精读 App：网页里正常读文章，点单词/划句子记下来，回到 DSH 跟我聊，我就能看见你勾的东西并讲解。

## 打开

```
http://127.0.0.1:18795/
```

（在手机 Chrome 里打开，可以「添加到主屏幕」，用起来像个 App。）

## 运行 / 调试

```sh
./runas.sh              # 前台跑，带请求日志，Ctrl-C 停
./runas.sh 18800        # 换端口
./runas.sh --quiet      # 前台跑，不打印日志
nohup ./runas.sh --quiet > server.log 2>&1 &   # 后台常驻
```

调试接口：

```sh
curl -s localhost:18795/api/ping
curl -s localhost:18795/api/state | python3 -m json.tool | head -40
curl -s localhost:18795/api/handoff          # 当前摘录拼成的提示词
curl -s -X POST localhost:18795/api/selection -H 'Content-Type: application/json' \
     -d '{"kind":"word","text":"ephemeral","articleId":"<文章id>"}'
```

页面里 `window.__reader` 是运行状态，`#/a/<文章id>` 可以直接深链到某篇（调试排版用）。

## 怎么用

1. **导入**：书架底部「导入一篇文章」——粘贴正文，或填链接自动抓正文。
2. **读**：正文就是普通文字流，没有任何框线或分段；点任意单词＝记下它（再点一下取消），长按拖选一句 → 浮条「记下这句」。
3. **导出**：底部并排两个按钮，点了就直接复制，**只导当前这一篇/这一章**：
   - **只摘录**：标题 ＋ 勾的单词句子，没有结尾指令 —— 直接发给我，我知道你在读哪篇。
   - **带全文**：同样的摘录，再带上这一篇（或这一章）的原文，最后附讲解指令。
   左边的「生词 N · 句子 N ›」点开是摘录抽屉，可以看/逐条删/清空。
   顶部 ☾/☀ 一键切亮色 / 暗色（Aa 里也有跟随系统）。
   或者在 DSH App 输入框上方点 **「精读」** 胶囊，只摘录版本直接写进输入框（插件 `local-reader` 负责这一步）。

## 书籍（分章）

一本书在数据里长这样：`{kind:"book", title, chapters:[{id,title,paragraphs}]}`。
分章不是程序做的——把整本书发给我，我分好章后 `POST /api/book` 写进去：

```sh
curl -s -X POST localhost:18795/api/book -H 'Content-Type: application/json' -d '{
  "title": "书名", "source": "作者，年份",
  "chapters": [{"title": "第一章 · ...", "text": "段落\n\n段落"}]
}'
```

书架里书会带「书」标；点进去是目录，章节页底部有 `‹ 上一章 / 目录 / 下一章 ›`，进度按章记。
普通文章没有这些按钮。

## 文件

| 文件 | 作用 |
|---|---|
| `server.py` | 服务器：发页面、存摘录、抓正文、生成摘录文本（纯标准库） |
| `www/index.html` | 整个前端（无框架、无 CDN、离线可用） |
| `samples.json` | 首次启动灌进去的三篇示例文章 |
| `data/state.json` | 全部数据：文章、勾选、设置、阅读进度 |
| `runas.sh` | 运行/调试入口 |
| `~/.dsh/dsh-go/plugins/local-reader/` | dsh-go 插件：把摘录写进输入框 |

## 设计上的两个硬约束

- **单词不是碎片**：正文里每个词只是一个行内 `span`，没有左右 padding、没有 margin、没有换行盒，行高和断行跟纯文本完全一致。高亮只改 `background`，不占布局。实测勾选前后段落高度都是 196px，一行都没变。
- **数据只有一份**：网页和插件都读同一个 `data/state.json`；插件通过 `127.0.0.1:18795/api/` 拿摘录，所以插件本身不存东西，也不依赖工作区路径。

## 内置词典

点词时弹一个小卡：音标 + 中文释义 + 是否已记入生词本，再点一次取消。
词典数据来自 **ECDICT**（MIT，77 万词条），这里裁成常用词库：

```sh
python3 build_dict.py /path/to/ecdict.csv     # 生成 data/dict/wordbank.db
```

- 只收 COCA/BNC 前 30000、Collins/Oxford 收录词，以及自己文章里出现过的词：**37237 词条 / 4.2MB**。
- 词条键是小写（`AI`、`API` 也能查到），带常见屈折还原（`toughest → tough`），连字符词会拆开找（`waistcoat-pocket → waistcoat`）。
- 查询全在服务端本地 SQLite 上：**单次 0.7ms**，过一层 HTTP 约 13ms；页面不下载任何词典数据。
- 当前书架 2527 个不同词，覆盖 **96.5%**，漏的基本是人名、缩写和 `aes-gcm` 这类技术合成词。

## 抓网页

- 走代理：环境变量 `READER_PROXY`（服务配置里已设为 `http://127.0.0.1:7890`），没设就走直连。
- 抓下来的正文会洗一遍：去掉标题重复的首段、推广尾巴（"get a free VPN"、"follow us" 之类）、`(new window)`、链接残留的多余空格。
- 英文正文标 `lang="en"`：中文环境下浏览器会用 CJK 全角字体画 `’ “ ”`，撇号后面会多半个字符的缝，标了语言才对。

## 性能

- 顶栏/底栏不用 `backdrop-filter` 毛玻璃了——滚动时每帧重算模糊是手机发烫掉帧的主因，现在改成实色。
- 滚动回调走 `requestAnimationFrame` 合并，滚动期间不读 `scrollHeight`；内容高度用 `ResizeObserver` 跟着重算。
- 顶部进度线用 `transform: scaleX()`，不触发布局。
- 页面是**文档滚动**（`window`），不是某个 div 滚动，配合 sticky 顶栏更省。

## 已知限制

- 抓取对反爬站点会失败（如 Wikipedia 返回 429），提示里会让你直接粘贴正文。
- 单词点选没有词典释义，讲解由 AI 在对话里给。
- 服务不会随手机开机自启；需要的话加一条 `runas.sh` 自启脚本即可。
