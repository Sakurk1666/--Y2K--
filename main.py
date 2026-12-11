"""LUNAK Media Player 入口。

启动一下，就有一台 2000 年的唱片机在等你 ✧(≖ ◡ ≖✿)
内核与 API 都在 app_core.py：这里只负责启动，
保持「入口不做业务」的惯例，方便打包时用同一个 spec。
"""
from app_core import main

if __name__ == "__main__":
    main()
