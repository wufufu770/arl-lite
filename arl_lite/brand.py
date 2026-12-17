"""arl_lite.brand

品牌名与标识 — 换名只改这一个文件。

Litehouse(轻灯塔)
  - ARL(灯塔)的直系血脉:Asset Reconnaissance Lighthouse
  - "lite" = 2G 内存、1 核 VPS、边缘小设备上照常亮灯
  - 灯塔的隐喻贯穿产品:扫描 = 扫海面,finding = 照到的礁石,
    数据源健康度 = 灯油的余量
"""
from __future__ import annotations

from . import __version__

NAME = "Litehouse"
NAME_ZH = "轻灯塔"
TAGLINE = "轻灯塔 · 边缘资产侦察"
TAGLINE_EN = "Litehouse — the asset recon lighthouse that fits on a edge box"

BANNER = f"""
      ███╗   ██╗██╗
      ████╗  ██║██║   ▄███╗
      ██╔██╗ ██║██║  ██╔═██╗   {NAME} {NAME_ZH} v{__version__}
      ██║╚██╗██║██║  ██║ ╚██╗   {TAGLINE}
      ██║ ╚████║██║  ██║  ██║   2G→128MB 内存 · 1 核 · 零 pip 依赖
      ╚═╝  ╚═══╝╚═╝  ╚═╝  ╚═╝
"""


def full_name() -> str:
    """品牌全名,例:Litehouse 0.7.8"""
    return f"{NAME} {__version__}"
