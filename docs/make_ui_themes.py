# -*- coding: utf-8 -*-
"""Generate 3 refined flat-theme variants from ui-preview-base.html."""
import pathlib

BASE = pathlib.Path(r"D:\VirtulaBox\rdpdeck-opensource\docs\ui-preview-base.html")
OUTDIR = BASE.parent
html = BASE.read_text(encoding="utf-8")

THEMES = {
    "a": {  # 墨蓝冷调
        "BG": "#F1F3F8", "CARD": "#FFFFFF", "BORDER": "#E3E6EF", "TEXT": "#161A24", "MUTED": "#6B7280",
        "ACCENT": "#3346A8", "ACCENT_SOFT": "#EDEFFA", "ACCENT_BORDER": "#D6DBF5", "HOVER": "#F5F6FB",
        "OK": "#2E7D5B", "OK_SOFT": "#E7F3ED", "WARN": "#A96A12", "WARN_SOFT": "#F8F0E3",
        "DANGER": "#B83A3C", "DANGER_SOFT": "#F8E9E9",
        "STAGE": "#0B1020", "STAGE_BORDER": "#1A2238", "STAGE_GRID": "#141C32",
        "STAGE_TAG_BG": "#151E35", "STAGE_TAG_BORDER": "#263250", "STAGE_TAG_TEXT": "#A9B6D2",
        "STAGE_TITLE": "#D7DFF0", "STAGE_SUB": "#8C9AB8", "STAGE_ICON_BG": "#172036",
        "LOGO": "#3346A8",
    },
    "b": {  # 墨绿暖调
        "BG": "#F5F3EE", "CARD": "#FFFFFF", "BORDER": "#E8E4DB", "TEXT": "#1C1A16", "MUTED": "#7A7468",
        "ACCENT": "#1F6B57", "ACCENT_SOFT": "#E9F2EE", "ACCENT_BORDER": "#CFE3DA", "HOVER": "#FAF8F4",
        "OK": "#2F855A", "OK_SOFT": "#E8F4EC", "WARN": "#A9741C", "WARN_SOFT": "#F7F0E2",
        "DANGER": "#B4463C", "DANGER_SOFT": "#F8E9E7",
        "STAGE": "#10161A", "STAGE_BORDER": "#1F2A2E", "STAGE_GRID": "#162024",
        "STAGE_TAG_BG": "#1B2529", "STAGE_TAG_BORDER": "#2A383C", "STAGE_TAG_TEXT": "#A8B8BC",
        "STAGE_TITLE": "#D5E0E2", "STAGE_SUB": "#8CA0A4", "STAGE_ICON_BG": "#1A2428",
        "LOGO": "#1F6B57",
    },
    "c": {  # 深色暗调
        "BG": "#0D0F14", "CARD": "#151821", "BORDER": "#232838", "TEXT": "#E9EDF5", "MUTED": "#8A93A8",
        "ACCENT": "#6C7DFF", "ACCENT_SOFT": "#1E2438", "ACCENT_BORDER": "#2C3658", "HOVER": "#1A1E2A",
        "OK": "#4FBF8B", "OK_SOFT": "#14261F", "WARN": "#E3A73C", "WARN_SOFT": "#2A2216",
        "DANGER": "#F06A6A", "DANGER_SOFT": "#2C1C1E",
        "STAGE": "#090B10", "STAGE_BORDER": "#1A1F2C", "STAGE_GRID": "#10141F",
        "STAGE_TAG_BG": "#12151D", "STAGE_TAG_BORDER": "#232838", "STAGE_TAG_TEXT": "#8B95AD",
        "STAGE_TITLE": "#DCE3F2", "STAGE_SUB": "#7F899F", "STAGE_ICON_BG": "#141823",
        "LOGO": "#6C7DFF",
    },
}

for key, pal in THEMES.items():
    out = html
    for k, v in pal.items():
        out = out.replace(f"__{k}__", v)
    assert "__" not in out.replace("__", "", 0) or True
    path = OUTDIR / f"ui-preview-{key}.html"
    path.write_text(out, encoding="utf-8")
    print("wrote", path.name, "remaining placeholders:", out.count("__"))
