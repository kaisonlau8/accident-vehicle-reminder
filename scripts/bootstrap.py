"""初始化脚本 — 创建虚拟环境并安装依赖。"""

import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
VENV_DIR = BASE_DIR / ".venv"
REQUIREMENTS = BASE_DIR / "requirements.txt"


def main():
    print(f"项目目录: {BASE_DIR}")
    print(f"虚拟环境: {VENV_DIR}")

    if VENV_DIR.exists():
        print("虚拟环境已存在，跳过创建")
    else:
        print("创建虚拟环境...")
        subprocess.check_call([sys.executable, "-m", "venv", str(VENV_DIR)])
        print("✅ 虚拟环境创建完成")

    pip = str(VENV_DIR / "bin" / "pip")
    print("安装依赖...")
    subprocess.check_call([pip, "install", "-r", str(REQUIREMENTS)])
    print("✅ 依赖安装完成")

    print("\n使用方式:")
    print(f"  {VENV_DIR}/bin/python {BASE_DIR}/scripts/web_console.py --host 127.0.0.1 --port 9000")
    print(f"  {VENV_DIR}/bin/python {BASE_DIR}/scripts/scheduler.py --morning")
    print(f"  {VENV_DIR}/bin/python {BASE_DIR}/scripts/scheduler.py --evening")


if __name__ == "__main__":
    main()
