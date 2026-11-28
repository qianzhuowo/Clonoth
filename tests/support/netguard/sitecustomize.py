"""测试期间 Python 子进程的外连守卫入口。

conftest 把本目录放进 PYTHONPATH，继承 os.environ 的子进程启动时自动导入本文件，
装上与 pytest 进程同一份守卫（clonoth_netguard）。只在测试环境（CLONOTH_TEST=1）生效。
"""
import os

if os.environ.get("CLONOTH_TEST") == "1":
    import clonoth_netguard

    clonoth_netguard.install()
