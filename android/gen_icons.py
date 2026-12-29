from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

ANDROID_DIR = Path(__file__).resolve().parent
PARA_DIR = ANDROID_DIR.parent
ICONS_DIR = PARA_DIR / "app" / "static" / "icons"
RES_DIR = ANDROID_DIR / "res"

LEGACY_SIZES = {
    "mipmap-mdpi": 48,
    "mipmap-hdpi": 72,
    "mipmap-xhdpi": 96,
    "mipmap-xxhdpi": 144,
    "mipmap-xxxhdpi": 192,
}

ADAPTIVE_FG_SIZES = {
    "mipmap-mdpi": 108,
    "mipmap-hdpi": 162,
    "mipmap-xhdpi": 216,
    "mipmap-xxhdpi": 324,
    "mipmap-xxxhdpi": 432,
}


def apply_rounded_mask(img: Image.Image, radius_ratio: float) -> Image.Image:
    """以超取樣遮罩產生平順圓角，避免在純黑背景上出現鋸齒。"""
    w, h = img.size
    scale = 4
    mask_hi = Image.new("L", (w * scale, h * scale), 0)
    draw = ImageDraw.Draw(mask_hi)
    r = int(round(w * scale * radius_ratio))
    draw.rounded_rectangle([0, 0, w * scale - 1, h * scale - 1], radius=r, fill=255)
    mask = mask_hi.resize((w, h), Image.Resampling.LANCZOS)
    out = img.convert("RGBA")
    out.putalpha(mask)
    return out


def apply_circle_mask(img: Image.Image) -> Image.Image:
    w, h = img.size
    scale = 4
    mask_hi = Image.new("L", (w * scale, h * scale), 0)
    draw = ImageDraw.Draw(mask_hi)
    draw.ellipse([0, 0, w * scale - 1, h * scale - 1], fill=255)
    mask = mask_hi.resize((w, h), Image.Resampling.LANCZOS)
    out = img.convert("RGBA")
    out.putalpha(mask)
    return out


def main() -> None:
    src_icon = Image.open(ICONS_DIR / "icon-512.png").convert("RGBA")
    src_maskable = Image.open(ICONS_DIR / "icon-maskable-512.png").convert("RGBA")

    for bucket, size in LEGACY_SIZES.items():
        out_dir = RES_DIR / bucket
        out_dir.mkdir(parents=True, exist_ok=True)
        resized = src_icon.resize((size, size), Image.Resampling.LANCZOS)
        apply_rounded_mask(resized, 115.0 / 512.0).save(out_dir / "ic_launcher.png", optimize=True)
        apply_circle_mask(resized).save(out_dir / "ic_launcher_round.png", optimize=True)

    for bucket, size in ADAPTIVE_FG_SIZES.items():
        out_dir = RES_DIR / bucket
        out_dir.mkdir(parents=True, exist_ok=True)
        fg = src_maskable.resize((size, size), Image.Resampling.LANCZOS)
        fg.save(out_dir / "ic_launcher_foreground.png", optimize=True)

    drawable_dir = RES_DIR / "drawable"
    drawable_dir.mkdir(parents=True, exist_ok=True)
    logo = src_icon.resize((192, 192), Image.Resampling.LANCZOS)
    apply_rounded_mask(logo, 115.0 / 512.0).save(drawable_dir / "ic_para_logo.png", optimize=True)
    print("Generated launcher icons and drawable/ic_para_logo.png")


if __name__ == "__main__":
    main()
