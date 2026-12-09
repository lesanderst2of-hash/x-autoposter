"""Interactive local X reading-token setup. No token argv and no API requests."""

import sys
from pathlib import Path

if sys.version_info < (3, 11):
    print("需要Python 3.11或以上；尚未读取凭据或调用API。")
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from xautoposter.x_tracker_connection import save_from_prompt  # noqa: E402


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--help"], ["-h"]):
        print("用法：python3 scripts/connect_x_tracker.py")
        print("在本机终端隐藏输入X读取用Bearer Token，仅保存项目.env，不联网、不启用追踪。")
        return 0
    if args:
        print("不接受命令参数中的凭据；请不带参数运行，再在本机隐藏输入。")
        return 2
    print("仅保存X公开数据读取凭据 SOURCE_X_BEARER_TOKEN，不是X发帖凭据。", flush=True)
    print("本次不联网、不充值、不验证API访问，不更改追踪与自动发布开关。", flush=True)
    result = save_from_prompt(ROOT / ".env")
    print(result["message"], flush=True)
    if result["token_saved"]:
        print("凭据已保存到本机.env（Mac权限600），请勿上传此文件或发送到聊天。", flush=True)
        if result.get("environment_override_present"):
            print("当前终端有另一项SOURCE_X_BEARER_TOKEN环境变量，程序会优先使用环境变量。", flush=True)
        print("后续云端需设置GitHub Actions Secret SOURCE_X_BEARER_TOKEN，", flush=True)
        print("并设置X_TRACKER_ENABLED=true及配置x_tracking.enabled=true。", flush=True)
        print("启用后的X读取会单独计费；先按自己的X API账户确认访问资格与费用，再做真实联调。", flush=True)
    return 0 if result["token_saved"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
