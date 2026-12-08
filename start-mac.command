#!/bin/bash
cd "$(dirname "$0")"
python3 bambu_bridge.py "$@" || echo "没能运行。macOS 第一次用 python3 会提示安装命令行工具，装好后再双击一次。"
read -n 1 -s -r -p "按任意键关闭"
