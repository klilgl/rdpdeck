"""RdpDeck —— RDP 子系统管理器。

2.x：自建原生宿主 + RDPGFX/H.264（AVC420）+ FFmpeg 解码。
2.0beta：wedge 预防/检测/恢复的测试迭代线（串行锁、看门狗、恢复阶梯）。
稳定线在 2.0 分支，本分支的改动验证通过后才合回。
"""

__version__ = "2.0beta"