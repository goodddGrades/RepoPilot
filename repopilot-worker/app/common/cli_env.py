"""给外部 CLI 子进程准备环境变量。

**为什么需要这一层**：宿主（桌面 IDE）会向所有子进程注入一批身份变量——
``CODEBUDDY_CONFIG_DIR``、``CODEBUDDY_HOST``、``CLIENT_INFO_PLUGIN_NAME``、
``NODE_OPTIONS=--require=...``。它们对宿主自己是必要的，对"被 Worker 拉起来的
同一个 CLI"却是致命的：CLI 会以宿主身份去读**加密**的凭据文件，读不出来
（``[AtRestEncryption] missing-key``）→ ``hasAccessToken=false`` → 401。
报出来的错误是 ``Authentication required``，看起来像"用户没登录"，
而用户其实登录得好好的。这个坑排查过一次，就不要在第二个调用点再踩一遍。

**为什么不是白名单**（只留 PATH/HOME）：Worker 往往在代理后面跑，白名单会把
``HTTPS_PROXY`` / ``SSL_CERT_FILE`` 一起丢掉，失败从"认证"变成"连不上"。
所以方向是**剥离已知污染项**，其余原样保留。

**凭据为什么还要额外剥**：CLI 自己去读自己的登录态；如果环境里恰好有
``ANTHROPIC_API_KEY`` 之类的密钥，CLI 会改用那把密钥，于是"谁在计费、
用的是哪个账号"就和平台记录的对不上。多剥一点，比事后解释便宜。
"""

from __future__ import annotations

import os

#: 宿主注入的身份变量前缀。带这些前缀的变量一律不传给子进程。
FOREIGN_ENV_PREFIXES = ("CODEBUDDY_", "WORKBUDDY_", "CLIENT_INFO_", "ACC_PRODUCT_")

#: 会劫持子进程加载路径 / 启动行为的变量（宿主用它们注入 shim）。
FOREIGN_ENV_NAMES = ("NODE_OPTIONS", "BASH_ENV", "PYTHONPATH", "WECOM_CLI_CONFIG_DIR")

#: 会让 CLI 绕过自身登录态的密钥变量。
CREDENTIAL_ENV_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY")


def clean_cli_env(*, drop_credentials: bool = True) -> dict[str, str]:
    """返回一份可直接传给 ``subprocess`` 的环境。

    ``drop_credentials=False`` 只用于"明知要给子进程注入密钥"的测试场景；
    生产路径一律保持默认，让 CLI 用自己的登录态。
    """
    blocked = set(FOREIGN_ENV_NAMES)
    if drop_credentials:
        blocked.update(CREDENTIAL_ENV_NAMES)
    return {
        key: value for key, value in os.environ.items()
        if key not in blocked and not key.startswith(FOREIGN_ENV_PREFIXES)
    }
