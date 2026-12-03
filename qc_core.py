"""Core QC logic (no Streamlit imports) so it can be tested on its own."""
import io
import re
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests
from PIL import Image

UA = {"User-Agent": "Mozilla/5.0 (ImageQC)"}

# Presets from seller-guide sources; confirm against your Seller Center.
PRESETS = {
    "Lazada": {"min_px": 500, "fill": 0.80},
    "Shopee": {"min_px": 500, "fill": 0.70},
}


# ---------- loading the Lazada export ----------
def load_export(file) -> pd.DataFrame:
    """Read a Lazada pricestock/sku export (sheet 'template'), dropping the
    instruction rows (Optional/Mandatory/description) under the header."""
    xl = pd.ExcelFile(file)
    sheet = "template" if "template" in xl.sheet_names else xl.sheet_names[0]
    df = xl.parse(sheet, dtype=str)
    df.columns = [str(c).strip() for c in df.columns]
    id_col = next((c for c in df.columns if c.lower() == "product id"), None)
    if id_col:
        df = df[df[id_col].fillna("").str.fullmatch(r"\d{5,}")]
    return df.reset_index(drop=True)


def image_columns(df: pd.DataFrame):
    return [c for c in df.columns if re.match(r"(?i)^(product\s*)?images?\s*\d*$", c)]


def attach_media(df, media, sku_col_df, sku_col_media, url_col_media, new_col="Variation Image"):
    """Equivalent of the VLOOKUP step: pull an image URL by SKU."""
    m = media[[sku_col_media, url_col_media]].dropna().astype(str)
    m = m.drop_duplicates(sku_col_media)  # VLOOKUP returns the first match
    m = m.rename(columns={sku_col_media: "_k", url_col_media: new_col})
    out = df.copy()
    out["_k"] = out[sku_col_df].astype(str).str.strip()
    out = out.merge(m, on="_k", how="left").drop(columns="_k")
    return out


def to_long(df, img_cols, id_cols):
    rows = []
    for c in img_cols:
        sub = df[id_cols + [c]].rename(columns={c: "Image URL"})
        sub.insert(len(id_cols), "Image Slot", c)
        rows.append(sub)
    long = pd.concat(rows, ignore_index=True)
    long["Image URL"] = long["Image URL"].fillna("").str.strip()
    long = long[long["Image URL"].str.startswith("http")]
    return long.reset_index(drop=True)


# ---------- image checks ----------
def fetch(url: str, timeout=15) -> bytes:
    r = requests.get(url, timeout=timeout, headers=UA)
    r.raise_for_status()
    return r.content


def _to_rgb(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
    return Image.alpha_composite(bg, img).convert("RGB")


def analyze_bytes(data: bytes, rules: dict, frame_png: bytes | None = None) -> dict:
    img = _to_rgb(Image.open(io.BytesIO(data)))
    w, h = img.size
    a = np.asarray(img).astype(np.int16)

    res = {"Width": w, "Height": h}
    res["Size OK"] = bool(min(w, h) >= rules["min_px"])
    res["Square"] = bool(abs(w - h) / max(w, h) <= 0.02)

    # frame region (ignored for fill/background checks)
    frame_mask = np.zeros((h, w), dtype=bool)
    if frame_png:
        fr = Image.open(io.BytesIO(frame_png)).convert("RGBA").resize((w, h), Image.LANCZOS)
        fa = np.asarray(fr)
        frame_mask = fa[..., 3] > 200
        if frame_mask.any():
            diff = np.abs(a[frame_mask] - fa[..., :3][frame_mask].astype(np.int16)).mean()
            res["Frame diff"] = round(float(diff), 1)
            res["Frame OK"] = bool(diff <= rules["frame_tol"])
        else:
            res["Frame diff"], res["Frame OK"] = None, None

    # white background: outer ring of the area not covered by the frame
    k = max(2, int(0.02 * min(w, h)))
    ring = np.zeros((h, w), dtype=bool)
    ring[:k, :] = ring[-k:, :] = ring[:, :k] = ring[:, -k:] = True
    if frame_mask.any():
        ys, xs = np.where(~frame_mask)
        if len(ys):
            y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
            ring = np.zeros((h, w), dtype=bool)
            ring[y0:y0 + k, x0:x1 + 1] = ring[y1 - k + 1:y1 + 1, x0:x1 + 1] = True
            ring[y0:y1 + 1, x0:x0 + k] = ring[y0:y1 + 1, x1 - k + 1:x1 + 1] = True
            ring &= ~frame_mask
    px = a[ring]
    white_ratio = float((px.min(axis=1) >= rules["white_thr"]).mean()) if len(px) else 0.0
    res["White bg %"] = round(white_ratio * 100, 1)
    res["White bg OK"] = bool(white_ratio >= 0.90)

    # product fill: bounding box of non-white pixels / usable area
    nonwhite = (a.min(axis=2) < rules["white_thr"]) & ~frame_mask
    if nonwhite.any():
        ys, xs = np.where(nonwhite)
        bbox = (ys.max() - ys.min() + 1) * (xs.max() - xs.min() + 1)
        usable = (~frame_mask).sum() if frame_mask.any() else w * h
        fill = bbox / usable
    else:
        fill = 0.0
    res["Fill %"] = round(float(fill) * 100, 1)
    res["Fill OK"] = bool(fill >= rules["fill"])
    return res


CHECKS = ["Size OK", "Square", "White bg OK", "Fill OK"]


def analyze_url(url, rules, frame_png=None) -> dict:
    try:
        res = analyze_bytes(fetch(url), rules, frame_png)
        checks = list(CHECKS)
        if "Frame OK" in res and res["Frame OK"] is not None:
            checks.append("Frame OK")
        failed = [c.replace(" OK", "") for c in checks if not res[c]]
        res["Auto QC"] = "PASS" if not failed else "FAIL"
        res["Fail reasons"] = ", ".join(failed)
    except Exception as e:  # network error, not an image, etc.
        res = {"Auto QC": "ERROR", "Fail reasons": str(e)[:80]}
    res["Image URL"] = url
    return res


def run_checks(urls, rules, frame_png=None, workers=8, progress=None):
    urls = list(dict.fromkeys(urls))  # unique, keep order
    out = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i, r in enumerate(ex.map(lambda u: analyze_url(u, rules, frame_png), urls), 1):
            out.append(r)
            if progress:
                progress(i / len(urls))
    return pd.DataFrame(out)
