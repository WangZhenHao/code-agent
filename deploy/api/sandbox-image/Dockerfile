# 沙箱镜像：官方运行时（自带 /execute + 文件 API）+ Node 24 + codegen CLI。
#
# 构建上下文是**仓库根**，不是模板目录：
#
#   docker build -f deploy/api/sandbox-image/Dockerfile \
#     -t code-agent/sandbox-base:latest .
#
# 为什么要从官方运行时派生：agent-sandbox 的编排器（sandbox-with-extensions.yaml）
# 只管 Pod 生命周期，**不执行命令**。SDK 的 commands.run 走 `POST /execute`，这个端点
# 必须由【镜像里的运行时】提供。官方 quickstart 的模板指向
# python-runtime-sandbox 镜像，它自带 FastAPI 运行时 —— 照着抄这个姿势即可，
# 不用自己写。派生 = 继承它的 /execute、/upload、/download、/list、/exists，
# 再叠上我们的 Node 与 codegen。
#
# /workspace **不预置任何模板**：沙箱启动时工作区是空的，由 agent 在会话里用
# `codegen init . -t <template>` 自己决定建什么项目。
#
# 已知限制：官方运行时的 /execute 用 shlex.split 拆参数、**不经 shell**，
# 所以 `npm run dev` 可以，`npm install && npm run dev` 不行。

# registry 换源：默认 npmmirror（国内加速）。内网/私有源部署时用它覆盖：
#   docker build --build-arg NPM_REGISTRY=https://npm.corp.internal/ ...
# 全局声明，codegen 构建阶段与主阶段各重新声明一次才能用。
ARG NPM_REGISTRY=https://registry.npmmirror.com

# codegen CLI 的构建阶段：主镜像要在装好 Node 之后才有编译器，所以单独用 node 镜像
# 编译，再把产物搬过去。pnpm 版本与 package/codegen/package.json 的 packageManager、
# CI 保持一致（11.20.0），避免用主镜像的 pnpm@12 读 11 生成的 lockfile。
FROM node:24-slim AS codegen-build
ARG NPM_REGISTRY
WORKDIR /src
RUN npm config set registry "$NPM_REGISTRY" && npm install -g pnpm@11.20.0
# 先只拷依赖清单，锁文件不变时这一层可复用。
COPY package/codegen/package.json package/codegen/pnpm-lock.yaml package/codegen/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY package/codegen/ ./
# prune --prod 后 node_modules 里只剩 commander；dist/ 与 template/ 原样保留。
RUN pnpm build && pnpm prune --prod

# python:3.14-slim 基座，自带 main.py + uvicorn，监听 8888。
FROM us-central1-docker.pkg.dev/k8s-staging-images/agent-sandbox/python-runtime-sandbox:latest-main

USER root

# Node 24 走 nodesource（base 的 debian 自带的 nodejs 太旧）。ripgrep / git 是
# 沙箱里做代码检索与版本操作的合理预置。build-essential 给 node-gyp 兜底
# （sharp 这类原生依赖没有预编译包时要用）。
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      gnupg \
      git \
      ripgrep \
      build-essential \
      python3 \
 && curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && rm -rf /var/lib/apt/lists/*

# pnpm：模板里很多前端项目用 pnpm，预装好省得沙箱里每次现装。
# 用 npm 全局装（root 的 prefix 在 /usr，装完落在 /usr/bin/pnpm），不用 corepack ——
# corepack 的 pnpm shim 首次运行要联网 prepare，而 Node 已计划移除 corepack。
RUN npm install -g pnpm@12

# codegen CLI 装到 /opt/codegen，软链到 /usr/local/bin/codegen。
# 不用 `npm pack` + 全局安装：npm 打包会把模板里的 .gitignore 吞掉（改写成 .npmignore），
# 生成的项目就会缺 .gitignore。直接搬 dist/、template/、package.json、node_modules/ 四件套：
# dist/index.js 用 require("../package.json") 读版本、scaffold.js 用 ../template 找模板，
# 这个同级布局正好吻合。
COPY --from=codegen-build /src/dist /opt/codegen/dist
COPY --from=codegen-build /src/template /opt/codegen/template
COPY --from=codegen-build /src/package.json /opt/codegen/package.json
COPY --from=codegen-build /src/node_modules /opt/codegen/node_modules
RUN chmod +x /opt/codegen/dist/index.js \
 && ln -sf /opt/codegen/dist/index.js /usr/local/bin/codegen

# /workspace 保持为空，但目录必须先存在：initContainer 的 seed-workspace 会执行
# `cp -a /workspace/. /mnt/data/`，源目录不存在会直接失败。归 1000，和卷的属主一致。
RUN mkdir -p /workspace && chown 1000:0 /workspace

# 官方运行时镜像里 uid 1000 没有 passwd 条目，HOME 默认是 /，npm 会去写 /.npm 然后
# EACCES（「cache folder contains root-owned files」）。给它一个真正的 home。
RUN mkdir -p /home/node && chown -R 1000:0 /home/node

# 以 1000 配置 registry 与 store。这里**不再预装任何项目依赖**：/workspace 初始为空，
# 依赖由 agent 用 codegen 建好项目后自己 `pnpm install`。
#
# store 放 /workspace/.pnpm-store 而不是 $HOME：卷（PVC 挂 /workspace）会随沙箱
# 暂停/恢复保留，store 跟着走，运行期 pnpm add 才能命中缓存；放容器可写层的话
# Pod 一删就没了。目录首次使用时会自动创建，不需要预建内容。
#
# registry 换源：写进 node 用户的 ~/.npmrc（下面 HOME=/home/node 就是它），而不是只给
# docker build 用 —— 沙箱运行期用户也是 1000、HOME 也是 /home/node，所以运行期
# `pnpm add` 同样走这个源，不必每次 extra 一个 --registry。
ARG NPM_REGISTRY=https://registry.npmmirror.com

USER 1000
ENV HOME=/home/node
RUN npm config set registry "${NPM_REGISTRY}" \
 && pnpm config set registry "${NPM_REGISTRY}" \
 && pnpm config set store-dir /workspace/.pnpm-store \
 && rm -rf "${HOME}/.npm/_cacache"

# 官方运行时 get_base_dir() 读这个：/execute 的 cwd 与文件 API 的根都指向 /workspace。
ENV SANDBOX_BASE_DIR=/workspace

# 刻意不覆盖 CMD/ENTRYPOINT —— 继承官方那条 `uvicorn main:app --host 0.0.0.0 --port 8888`，
# 它就是 /execute 服务本身。
