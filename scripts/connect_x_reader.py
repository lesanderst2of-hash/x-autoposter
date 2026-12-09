"""Human-operated hidden credential setup. Never runs a platform command."""

import getpass
import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from xautoposter.x_reader_config import save_credentials  # noqa: E402


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("请本人在终端运行；不接受命令行参数、管道或聊天中的凭据。")
        return 2
    print("只保存你本人 X 会话的两个读取凭据；随后明确采集时仅发送给 X。")
    print("不会读取浏览器、调用 X、启用定时或修改发帖开关。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            values = {"TWITTER_AUTH_TOKEN": getpass.getpass("auth_token（隐藏输入）："),
                      "TWITTER_CT0": getpass.getpass("ct0（隐藏输入）：")}
        save_credentials(Path(__file__).resolve().parents[1], values)
    except (ValueError, OSError, EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print("未完成保存；请检查输入与专用文件权限。没有联网或启用采集。")
        return 2
    print("已私密保存至 .x-reader.env。请运行 x-reader-check；联网采集需要单独明确触发。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
