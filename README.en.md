# Miliastra Wonderland Asset Hub

Miliastra Wonderland levels, assets and node graphs (GIL and GIA files) shared by developers. Browse and download: [Asset Hub](https://savormundane.github.io/miliastra-wonderland-hub/en/) · [简体中文](README.md)

## Share your work

Fill in the details on the [share page](https://savormundane.github.io/miliastra-wonderland-hub/en/share.html), or [open the share form](https://github.com/savormundane/miliastra-wonderland-hub/issues/new?template=share.yml) directly, then drag your GIL or GIA file in as a `.zip` and submit it. GitHub issues do not accept `.gil` or `.gia` attachments, so the upload has to be zipped; once published, the hub serves the `.gil` or `.gia` file itself, with nothing to unzip. You need a GitHub account. The form is in Chinese; the share page fills it in for you.

Shared works are **public**: other developers can download, use and modify them. The author keeps the copyright.

## Official templates

The hub has a separate section with 19 official Genshin Impact level templates, stored in `assets/official-<number>/`. Copyright HoYoverse. Neither the Miliastra Wonderland plugin nor the Asset Hub holds any rights. A maintainer adds them directly instead of through the share process below, and they get the same automatic check from the plugin.

## How a work gets published

1. **Automatic check.** When a share post is opened or edited, Actions reads the files with the read-only tools of the [Miliastra Wonderland plugin](https://github.com/savormundane/miliastra-wonderland-plugin) and replies with the result: the number of node graphs, signals, structs and script mounts, plus a structure audit. A file the plugin cannot read does not block publishing; its page says it was not checked.
2. **Review.** A maintainer looks at the result and the files, then adds the 「通过」 (approved) label.
3. **Publishing.** Actions checks again that the files are the same ones that were reviewed, unpacks the `.gil`, `.gia` and note files from the zip, commits them to `assets/<number>/` (the zip itself is not kept), updates the site and closes the post.

Editing a share post runs the check again and removes an existing 「通过」 label, so the work needs another review.

## Getting everything at once

Every published `.gil` and `.gia` file sits directly under `assets/<number>/` in this repository. To fetch them all, clone the repository or read the site's [index.json](https://savormundane.github.io/miliastra-wonderland-hub/index.json): it lists each work's file paths, sizes and SHA-256 digests, and each path appended to the site address is a download link.

## Labels

| Label | Meaning |
| --- | --- |
| 分享 (share) | Added by the share form. Only posts with this label are checked |
| 待审核 (awaiting review) | Passed the automatic check and waits for a maintainer |
| 需修改 (needs changes) | The automatic check found problems. Editing the post runs it again |
| 通过 (approved) | A maintainer confirmed it can be published |
| 已上架 (published) | Committed and live on the site |

## Maintenance

- `tools/hub.py`: check (`check`), prepare files for publishing (`stage`) and build the site (`build`). The site is built in Chinese at the root and in English under `en/`. To add official templates, run `official`: `python -B tools/hub.py official --plugin <plugin folder> file.gil …` adds one item per file under `assets/official-<number>/`.
- `tools/test_hub.py`: offline tests. They need the plugin source: `HUB_PLUGIN=<plugin folder> python -B tools/test_hub.py`.
- The check and prepare jobs can only read. The job that can write only commits files that are already prepared and never runs shared content.

The Asset Hub is not an official HoYoverse project.
