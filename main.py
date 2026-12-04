# -*- coding: utf-8 -*-
import sys


def main():
    if sys.argv[1:] in (["--memory-new-generation"], ["--memory-new-empty-history"]):
        from modules.memory_bank.maintenance import main as reset
        return reset()
    if sys.argv[1:] not in ([], ["--memory-new-generation-and-run"]):
        print("未知参数；直接运行 python main.py 即可。", file=sys.stderr)
        return 2
    from modules.launcher import main as run
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
