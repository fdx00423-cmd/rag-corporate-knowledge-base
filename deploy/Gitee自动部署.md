# Gitee → 云效 Flow → 阿里云 Docker 自动部署

目标：向 Gitee 的 `main` 分支推送代码后，Flow 自动打包源码，传到现有服务器，构建并更新前后端容器。

仓库：`git@gitee.com:Feng-Xu-u/rag-corporate-knowledge-base.git`。

现有部署目录按项目记录为 `/opt/enterprise-kb`。配置前在服务器确认实际路径和容器状态；本说明不代表已经连接服务器验证。

## 1. 本地上传代码

仓库建议设为私有，默认分支使用 `main`。本项目已补充 `.gitignore`，排除账号文件、临时目录、生产配置、数据和备份。`.gitignore` 对已经被 Git 跟踪过的文件不生效；后续不要强制添加这些文件。

首次上传后，每次更新在 PowerShell 中执行：

```powershell
Set-Location 'C:\Users\your-user\Desktop\项目\R\2'
git status
git add .
git diff --cached --stat
git commit -m "Update application"
git push origin main
```

## 2. 创建 Flow 流水线并关联 Gitee

在阿里云云效 Flow 创建流水线，关联本 Gitee 仓库。私有仓库使用 Flow 的服务连接完成授权，令牌保存在平台凭据设置中。

- 默认分支：`main`。
- 开启代码源触发，事件选“代码提交”，分支过滤为 `^main$`。
- 将 Flow 给出的 Webhook URL 添加到 Gitee 仓库的 WebHooks 设置中，开启推送事件。
- 同一生产环境设为串行运行，避免多次提交同时下载、覆盖同一个部署包。
- 流水线先配置为手动运行，首次验证成功后再启用自动触发。

官方说明：[代码源触发](https://help.aliyun.com/zh/yunxiao/user-guide/code-source-trigger)。

## 3. 构建阶段：打包并上传源码

添加执行 Shell 的构建步骤，工作目录为仓库根目录：

```sh
sh deploy/package-flow.sh
```

这个阶段只打包源码，Docker 构建在目标服务器执行。输出为 `work/enterprise-kb-source.tar.gz`，运行数据、生产配置、依赖目录和本地账号文件均被排除。

添加“构建物上传”步骤：

| 设置 | 值 |
| --- | --- |
| 制品名称 | `enterprise-kb-source` |
| 打包路径 | `work/enterprise-kb-source.tar.gz`，只填这一项 |
| 制品中包含打包路径的目录 | 不勾选 |

Flow 会再把该文件封装成一个制品压缩包，因此部署阶段需要解压两层。不要直接上传整个项目目录。

官方说明：[制品上传](https://help.aliyun.com/zh/yunxiao/user-guide/upload-general-product-warehouse)。

## 4. 接入现有服务器

在 Flow 的主机组管理中添加 ECS 或按页面提示安装 Runner。执行部署的账号需要能够访问 Docker 和现有项目目录。

先在服务器检查：

```sh
cd /opt/enterprise-kb
docker compose version
docker compose -f docker-compose.aliyun.yml ps
command -v rsync
command -v flock
mkdir -p /opt/enterprise-kb-flow
```

如果缺少 rsync，在 Ubuntu/Debian 使用 `apt-get install -y rsync`；在支持 dnf 的系统使用 `dnf install -y rsync`。`flock` 通常由 util-linux 提供。

服务器必须保留现有 `.env`、`deploy/.env.production`、`deploy/mysql.env`、`deploy/mysql-app.json` 和 `deploy/mysql-vectors`。MySQL 服务应正常运行。这条流水线只更新已有安装，不初始化数据库。

首次切换自动部署前可先按现有维护流程备份：`sh deploy/backup.sh`。这个备份会短暂停止后端。

## 5. 部署阶段：选择“主机部署”任务

| 设置 | 值 |
| --- | --- |
| 部署时下载制品 | 勾选 |
| 制品 | 上一步的 `enterprise-kb-source` |
| 主机组 | 现有服务器所在主机组 |
| 下载路径 | `/opt/enterprise-kb-flow/package.tgz`，是完整文件路径 |
| 执行用户 | 有 Docker 和目录权限的账号 |

将下列内容放到“部署脚本”中：

```sh
set -eu
run_dir=$(mktemp -d /tmp/enterprise-kb-flow.XXXXXX)
mkdir "$run_dir/bundle" "$run_dir/source"

# 第一层是 Flow 构建物上传生成的制品包。
tar -xzf /opt/enterprise-kb-flow/package.tgz -C "$run_dir/bundle"
# 第二层是本项目生成的源码包。
tar -xzf "$run_dir/bundle/enterprise-kb-source.tar.gz" -C "$run_dir/source"

sh "$run_dir/source/deploy/deploy-flow.sh" "$run_dir/source"
```

如果实际应用路径不同，在最后一行前添加 `export KB_DEPLOY_DIR=/你的实际目录`。使用已有应用的专用目录，不要指定 `/opt` 或共享文件目录。

脚本会检查现有配置和 MySQL，使用 rsync 更新代码并删除旧源码，构建前后端镜像，再重建这两个容器并等待健康检查。`deploy/runtime-excludes.txt` 中的路径同时受到复制和删除保护；不要添加 `--delete-excluded`。

前端也会重建，以便 Nginx 解析后端的新容器地址。MySQL 不会由部署脚本重建，数据卷和向量目录继续使用已有数据。代码构建失败时不会执行容器更新；更新后的健康检查失败会使流水线失败。

官方说明：[主机部署及 Docker Compose 配置](https://help.aliyun.com/zh/yunxiao/user-guide/host-deployment-1)。

## 6. 验证并开启自动部署

1. 手动运行一次流水线，确认打包、传输、Docker 构建和健康检查成功。
2. 打开线上网站，检查登录、原有文档、历史会话及问答。
3. 在 Flow 启用 `main` 推送自动触发，提交一个小的页面改动并推送，验证网站更新。

本方案在容器切换时有短暂停机，不提供自动回滚。数据库结构迁移、Embedding 模型切换和数据恢复沿用专门维护流程，不放入普通代码推送中。回退代码可将已验证版本重新提交并推送；涉及数据库变更时必须先确认兼容性。部署解压目录位于服务器 `/tmp/enterprise-kb-flow.*`，可按服务器临时文件维护策略清理。

本地脚本和打包校验不能代替首次真实服务器部署验证。
