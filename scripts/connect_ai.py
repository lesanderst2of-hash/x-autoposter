"""Run the explicit AI connection flow from a downloaded Mac project."""

import os
import sys
from pathlib import Path

if sys.version_info < (3, 11):
    print("需要Python 3.11或以上；尚未读取密钥或调用API。")
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from xautoposter.ai_connection import connect, diagnose  # noqa: E402
from xautoposter.config import load  # noqa: E402
from xautoposter.security import atomic_write  # noqa: E402

if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Local OpenAI setup or keyless network diagnosis")
    parser.add_argument("--diagnose", action="store_true")
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--proxy-port", type=int)
    network.add_argument("--direct", action="store_true")
    args = parser.parse_args()
    if args.diagnose:
        print("无密钥诊断：检查目录写入与官方HTTPS连接，不读取.env、不发送认证信息。")
    else:
        print("只连接OpenAI API。密钥在本机隐藏输入，不会发送到聊天或网页。")
    print("本次不调用付费生成，不连接Buffer/X，不开通任何订阅。")
    try:
        cfg = load()
    except (OSError, ValueError):
        print("本地配置无法加载；请先运行start-mac.command进行离线自检。未读取密钥。")
        raise SystemExit(1) from None
    network = {"proxy_port": args.proxy_port, "direct": args.direct}
    result = diagnose(cfg, **network) if args.diagnose else connect(cfg, **network)
    print("状态：" + result["status"])
    print(result["message"])
    print("所选模型：" + result["model"])
    route = result.get("route", {})
    if route.get("mode") == "local_http_proxy":
        print("OpenAI网络：本机HTTP代理 127.0.0.1:" + str(route["proxy_port"]) + "；官方HTTPS证书校验开启。")
    elif route.get("mode") == "direct":
        print("OpenAI网络：直连官方API；没有检测到已启用的受支持本机代理。")
    if result.get("error_code"):
        print("错误代码：" + result["error_code"] + "；失败阶段：" + result["failure_stage"])
    if result.get("http_status"):
        print("HTTP状态：" + str(result["http_status"]))
    runtime = result.get("runtime", {})
    print("Python：" + runtime.get("python_version", "unknown") + "；" + runtime.get("python_executable", "unknown"))
    if result.get("error_code") == "tls_certificate" and runtime.get("certificate_install_command"):
        print("当前官方Python附带的证书安装入口：" + runtime["certificate_install_command"])
    if runtime.get("proxy_environment_present"):
        print("检测到代理环境变量；当前安全传输不会使用这些变量，网络诊断与主程序路径一致。")
    if result.get("environment_override_present"):
        print("注意：当前终端另有OPENAI_API_KEY环境变量，主程序会优先使用它。")
    if result["key_saved"]:
        print("本地密钥已保存为.env（Mac权限600）。请勿上传此文件。")
        print("需要验证实际生成时，再运行：python3 -m xautoposter check-ai --paid")
        print("付费测试费用继续记录；金额额度遵循项目配置，不自动重试。")
    report = "ai-network.json" if args.diagnose else "ai-connection.json"
    try:
        (ROOT / "reports").mkdir(exist_ok=True)
        atomic_write(ROOT / "reports" / report, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        print("无密钥诊断报告：reports/" + report)
    except (OSError, ValueError):
        print("报告无法保存；以上显示的认证/密钥保存结果仍有效。请检查reports目录权限。")
    success = result.get("https_response_received") if args.diagnose else result["key_saved"]
    raise SystemExit(0 if success else 1)
