# 千星奇域资产中心

开发者分享的千星奇域关卡、资产和节点图（GIL、GIA文件）。浏览和下载：[资产中心](https://savormundane.github.io/miliastra-wonderland-hub/) · [English](README.en.md)

## 分享作品

在[分享页](https://savormundane.github.io/miliastra-wonderland-hub/share.html)填好信息，或直接[打开分享表单](https://github.com/savormundane/miliastra-wonderland-hub/issues/new?template=share.yml)，把 GIL 或 GIA 打成 `.zip` 拖进去提交。GitHub 的 Issue 不收 `.gil`、`.gia` 附件，所以上传时要先打包；上架后资产中心直接放出 `.gil`、`.gia`，不用再解压。需要一个 GitHub 账号。

分享的作品是**公开**的，其他开发者可以下载、使用和修改。版权归作者。

## 官方模板

资产中心单独一栏收录 19 个原神官方关卡模板，文件在 `assets/official-编号/`。版权归米哈游，千星奇域开发插件和资产中心不拥有版权。官方模板由维护者直接加入，不走下面的分享流程，同样经过插件的自动检查。

## 上架流程

1. **自动检查。** 提交或编辑分享帖后，Actions 用[千星奇域开发插件](https://github.com/savormundane/miliastra-wonderland-plugin)的只读工具读取文件，在帖子里回复检查结果：节点图、信号、结构体、脚本挂载的数量，以及结构审计。插件读不出的文件不影响上架，详情页会注明「未检查」。
2. **人工审核。** 维护者看过检查结果和文件后，打上「通过」标签。
3. **上架。** Actions 再检查一次，确认文件和审核时是同一份，然后把压缩包里的 `.gil`、`.gia` 和说明文件解出来，提交到 `assets/编号/`（不保留压缩包），更新网站并关闭分享帖。

编辑分享帖会重新检查，已有的「通过」标签会被撤掉，需要重新审核。

## 批量获取

所有已上架作品的 `.gil`、`.gia` 都直接放在仓库的 `assets/编号/` 下。要一次拿全部，可以克隆这个仓库，或者读网站的 [index.json](https://savormundane.github.io/miliastra-wonderland-hub/index.json)：里面列出每个作品的文件路径、大小和 SHA-256，把路径接在网站地址后面就能下载。

## 标签

| 标签 | 含义 |
| --- | --- |
| 分享 | 分享表单自动加上，只有带这个标签的帖子会被检查 |
| 待审核 | 自动检查通过，等维护者看 |
| 需修改 | 自动检查发现问题，作者编辑后会重新检查 |
| 通过 | 维护者确认可以上架 |
| 已上架 | 已提交并更新网站 |

## 维护

- `tools/hub.py`：检查（`check`）、准备上架文件（`stage`）、生成网站（`build`），中文在根目录，英文在 `en/` 下。加入官方模板用 `official`：`python -B tools/hub.py official --plugin 插件目录 文件.gil …`，每个文件一项，放进 `assets/official-编号/`。
- `tools/test_hub.py`：离线测试，需要插件源码目录：`HUB_PLUGIN=插件目录 python -B tools/test_hub.py`。
- 检查和准备上架的任务只有读权限；有写权限的任务只提交已经准备好的文件，不运行分享的内容。

资产中心不是米哈游官方项目。
