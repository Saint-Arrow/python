#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容入口：编排逻辑已迁移到 base/service_launcher.py，配置集中在公司私有目录 company_conf。

    python nmos_all.py
    等价于
    python base/service_launcher.py -f company_conf/services_nmos.json
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
LAUNCHER = os.path.join(ROOT, "base", "service_launcher.py")
SERVICES = os.path.join(ROOT, "company_conf", "services_nmos.json")

if not os.path.isfile(SERVICES):
    sys.exit("未找到配置 %s（company_conf 为公司私有目录，需单独获取）" % SERVICES)

sys.argv = [LAUNCHER, "-f", SERVICES] + sys.argv[1:]
with open(LAUNCHER, "r", encoding="utf-8") as _f:
    exec(compile(_f.read(), LAUNCHER, "exec"), {"__name__": "__main__", "__file__": LAUNCHER})
