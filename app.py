import io, re, zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, unquote

import numpy as np
import pandas as pd
import requests
import streamlit as st
from PIL import Image, ImageFilter

st.set_page_config(page_title="Marketplace QC", layout="wide")

# ================= Marketplace Image QC



MPS = ["Lazada", "Shopee", "TikTok"]

# ---------------------------------------------------------------- helpers
def _strip_views(data):
    """Some exports (Shopee/TikTok) carry an invalid <sheetViews> block that openpyxl
    rejects. View settings are irrelevant for the data, so drop them."""
    import zipfile
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for n in zin.namelist():
            d = zin.read(n)
            if n.startswith("xl/worksheets/") and n.endswith(".xml"):
                d = re.sub(rb"<(\w+:)?sheetViews>.*?</(\w+:)?sheetViews>", b"", d, flags=re.S)
                d = re.sub(rb"<(\w+:)?sheetViews\s*/>", b"", d)
            zout.writestr(n, d)
    return out.getvalue()

def read_any(f, sheet=None):
    if f is None:
        return None
    f.seek(0)
    if f.name.lower().endswith(".csv"):
        try:
            return pd.read_csv(f, dtype=str).fillna("")
        except UnicodeDecodeError:
            f.seek(0)
            return pd.read_csv(f, dtype=str, encoding="latin-1").fillna("")
    data = f.read()
    try:
        return pd.read_excel(io.BytesIO(data), sheet_name=sheet or 0, dtype=str).fillna("")
    except Exception:
        return pd.read_excel(io.BytesIO(_strip_views(data)), sheet_name=sheet or 0, dtype=str).fillna("")

def sheet_names(f):
    f.seek(0)
    data = f.read()
    try:
        return pd.ExcelFile(io.BytesIO(data)).sheet_names
    except Exception:
        return pd.ExcelFile(io.BytesIO(_strip_views(data))).sheet_names

def find_col(cols, *keys):
    for k in keys:
        for c in cols:
            if k in re.sub(r"[^a-z0-9]", "", str(c).lower()):
                return c
    return None

def image_cols(cols):
    return [c for c in cols if "image" in str(c).lower() or "img" in str(c).lower() or "photo" in str(c).lower()]

def fname(url):
    return unquote(urlparse(url).path.split("/")[-1]).lower()

def stem(name):
    return re.sub(r"\.(jpg|jpeg|png|webp|gif)$", "", name.lower().strip())

def analyse(url, frame):
    """Download one image, keep only tiny derived data (never the full image)."""
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        if len(r.content) > 25_000_000:
            return None
        im = Image.open(io.BytesIO(r.content))
        w, h = im.size
        im.draft("RGB", (600, 600))
        small = im.convert("RGBA").resize((256, 256))
        del r, im
        return dict(w=w, h=h, hash=dhash(small),
                    fscore=score_pil(small, frame) if frame is not None else None)
    except Exception:
        return None

def _px(img):
    return getattr(img, "get_flattened_data", img.getdata)()

def dhash(img, n=16):
    g = img.convert("L").resize((n + 1, n))
    px = list(_px(g))
    bits = 0
    for y in range(n):
        for x in range(n):
            bits = (bits << 1) | (px[y * (n + 1) + x] > px[y * (n + 1) + x + 1])
    return bits

def ham(a, b):
    return bin(a ^ b).count("1")

def frame_score(img, frame):
    """Mean abs diff (0-255) between image and frame, only where the frame is
    drawn (alpha mask). Opaque frame -> compare the outer border band."""
    S = 256
    im = img.convert("RGB").resize((S, S))
    fr = frame.resize((S, S))
    alpha = fr.getchannel("A")
    if alpha.getextrema()[0] > 250:  # opaque: use border band only
        m = Image.new("L", (S, S), 0)
        b = int(S * 0.08)
        m.paste(255, (0, 0, S, b)); m.paste(255, (0, S - b, S, S))
        m.paste(255, (0, 0, b, S)); m.paste(255, (S - b, 0, S, S))
    else:
        m = alpha.point(lambda v: 255 if v > 30 else 0)
    a, f, mk = _px(im), _px(fr.convert("RGB")), list(_px(m))
    tot = cnt = 0
    for p, q, k in zip(a, f, mk):
        if k:
            tot += sum(abs(p[i] - q[i]) for i in range(3)) / 3
            cnt += 1
    return tot / cnt if cnt else 255.0

def label_slot(col):
    c = str(col).lower()
    if "variant" in c or "sku" in c: return "SKU variant image"
    if "media" in c: return "Media center main image"
    if "main" in c or "cover" in c: return "Main image"
    m = re.search(r"(\d+)", c)
    return f"Image {m.group(1)}" if m else str(col)

def to_long(df, mp, sku_col, pid_col, img_cols, pidmap=None):
    pidmap = pidmap or {}
    rows = []
    for _, r in df.iterrows():
        for c in img_cols:
            u = str(r[c]).strip()
            if u.startswith("//"):
                u = "https:" + u
            if u.startswith("http"):
                sku = str(r[sku_col]).strip()
                pid = pidmap.get(sku) or (str(r[pid_col]).strip() if pid_col else "")
                rows.append(dict(Marketplace=mp, PID=pid,
                                 SellerSKU=sku, Slot=label_slot(c),
                                 Column=c, URL=u, File=fname(u)))
    return pd.DataFrame(rows, columns=["Marketplace", "PID", "SellerSKU", "Slot", "Column", "URL", "File"])

def image_qc_page():
    st.title("Marketplace Image QC (Lazada / Shopee / TikTok)")
    # ---------------------------------------------------------------- sidebar
    with st.sidebar:
        st.header("QC rules")
        frame_file = st.file_uploader("Sample frame (PNG with transparency best)", type=["png", "jpg", "jpeg", "webp"])
        frame_tol = st.slider("Frame max difference (higher = more tolerant)", 5, 100, 35)
        fa_mode = st.selectbox("Frame area", ["Auto", "Transparent", "Non-white", "Border"])
        fa_border = st.slider("Border thickness % (Border mode)", 3, 30, 12) / 100
        min_size = st.number_input("Min size (px, shortest side)", value=550, step=10)
        hash_tol = st.slider("Same-image tolerance (hash distance, 0 = identical)", 0, 60, 20)
        workers = st.slider("Download threads", 2, 32, 12)
        frame_rule = st.radio("Frame found in marketplace report when...",
                              ["Any image has frame", "Main image has frame", "All images have frame"])

    tab_master, tab_files, tab_run, tab_res = st.tabs(
        ["1. Media master", "2. Marketplace files", "3. Run QC", "4. Results"])

    # ---------------------------------------------------------------- tab 1
    with tab_master:
        st.subheader("Media data master (image checking master)")
        st.caption("Upload the master with Seller SKU and the image file name(s). "
                   "Include the image URL columns so the frame can be verified on master images; "
                   "file names are also matched per SellerSKU.")
        mf = st.file_uploader("Master file (.xlsx / .csv)", type=["xlsx", "csv"], key="master")
        master = read_any(mf)
        m_sku = m_files = None
        m_pid = "(none)"
        if master is not None:
            cols = list(master.columns)
            m_sku = st.selectbox("Seller SKU column", cols, index=cols.index(find_col(cols, "sellersku", "sku")) if find_col(cols, "sellersku", "sku") in cols else 0)
            guess = [c for c in cols if re.search(r"file|image|img|name|url", str(c), re.I) and c != m_sku]
            m_files = st.multiselect("File name / image columns", cols, default=guess)
            m_pid = st.selectbox("Product ID column (optional)", ["(none)"] + cols)
            st.dataframe(master.head(20))

    # ---------------------------------------------------------------- tab 2
    with tab_files:
        cfg = {}
        for col, mp in zip(st.columns(3), MPS):
            with col:
                st.subheader(mp)
                parts, pidmap = [], {}
                st.markdown("**Sales info / Stock & Price report** (SellerSKU, Product ID, image URLs)")
                si = st.file_uploader(f"{mp} sales info", type=["xlsx", "csv"], key=mp + "si")
                if si is not None:
                    ssheet = None
                    if si.name.lower().endswith("xlsx"):
                        sn = sheet_names(si)
                        ssheet = st.selectbox(f"{mp} sales info sheet", sn, key=mp + "sis")
                        si.seek(0)
                    sdf = read_any(si, ssheet)
                    scols = list(sdf.columns)
                    gs = find_col(scols, "sellersku", "sku")
                    gp = find_col(scols, "productid", "itemid", "pid")
                    s_sku = st.selectbox("SellerSKU column", scols, key=mp + "sisk", index=scols.index(gs) if gs in scols else 0)
                    s_pid = st.selectbox("Product ID column", scols, key=mp + "sipd", index=scols.index(gp) if gp in scols else 0)
                    s_imgs = st.multiselect("Image URL columns", scols, default=image_cols(scols), key=mp + "sii")
                    for k, v in zip(sdf[s_sku].astype(str).str.strip(), sdf[s_pid].astype(str).str.strip()):
                        if k and v and k not in pidmap:
                            pidmap[k] = v
                    st.caption(f"{len(pidmap)} SellerSKU -> PID pairs")
                    parts.append(to_long(sdf, mp, s_sku, s_pid, s_imgs))
                st.markdown("**Image export** (optional, extra image URLs)")
                f = st.file_uploader(f"{mp} export", type=["xlsx", "csv"], key=mp)
                if f is not None:
                    sheet = None
                    if f.name.lower().endswith("xlsx"):
                        names = sheet_names(f)
                        sheet = st.selectbox(f"{mp} sheet", names,
                                             index=names.index("template") if "template" in names else 0, key=mp + "s")
                        f.seek(0)
                    df = read_any(f, sheet)
                    cols = list(df.columns)
                    sku = st.selectbox("SellerSKU column ", cols, key=mp + "k",
                                       index=cols.index(find_col(cols, "sellersku", "sku")) if find_col(cols, "sellersku", "sku") in cols else 0)
                    pid = st.selectbox("PID column ", ["(none)"] + cols, key=mp + "p",
                                       index=(["(none)"] + cols).index(find_col(cols, "productid", "itemid", "pid")) if find_col(cols, "productid", "itemid", "pid") in cols else 0)
                    imgs = st.multiselect("Image columns ", cols, default=image_cols(cols), key=mp + "i")
                    parts.append(to_long(df, mp, sku, None if pid == "(none)" else pid, imgs, pidmap))
                if parts:
                    d = pd.concat(parts, ignore_index=True)
                    d = d[d.SellerSKU != ""].drop_duplicates(["SellerSKU", "URL"])
                    cfg[mp] = d
                    if d.empty:
                        st.error("No image URLs found (values must start with http:// or https://). "
                                 "Check the image columns / sheet. TikTok 'batchedit' files usually have no image URLs.")
                    else:
                        st.success(f"{len(d)} image links, {d.SellerSKU.nunique()} SKUs")
                        nopid = int((d.PID == "").sum())
                        if nopid:
                            st.warning(f"{nopid} image rows have no Product ID")

    # ---------------------------------------------------------------- tab 3
    with tab_run:
        if not cfg:
            st.info("Upload at least one marketplace export in tab 2.")
        elif st.button("Run QC", type="primary"):
            long = pd.concat(cfg.values(), ignore_index=True)
            if long.empty:
                st.error("No image URLs were found in any marketplace file. Go to tab 2 and check the image columns.")
                st.stop()
            frame = [prep_frame(Image.open(frame_file), fa_mode, fa_border)] if frame_file else None
            mrows = []
            if master is not None and m_sku and m_files:
                for _, r in master.iterrows():
                    k = str(r[m_sku]).strip()
                    for c in m_files:
                        v = str(r[c]).strip()
                        if v.startswith("//"):
                            v = "https:" + v
                        if v.startswith("http"):
                            mrows.append((k, v))
            mlong = pd.DataFrame(mrows, columns=["SellerSKU", "URL"])
            msk = set(master[m_sku].astype(str).str.strip()) if master is not None and m_sku else set()
            urls = list(set(long["URL"]) | set(mlong["URL"]))
            prog = st.progress(0.0, text="Downloading and analysing images...")

            def work(u):
                return u, analyse(u, frame)

            info = {}
            with ThreadPoolExecutor(workers) as ex:
                for i, (u, d) in enumerate(ex.map(work, urls), 1):
                    info[u] = d
                    prog.progress(i / len(urls))
            prog.empty()

            def get(u, k):
                d = info.get(u)
                return d[k] if d else None

            long["Width"] = long.URL.map(lambda u: get(u, "w"))
            long["Height"] = long.URL.map(lambda u: get(u, "h"))
            long["Loaded"] = long.URL.map(lambda u: info.get(u) is not None)
            long["SizeOK"] = long.apply(lambda r: r.Loaded and min(r.Width, r.Height) >= min_size, axis=1)
            if frame is not None:
                long["FrameDiff"] = long.URL.map(lambda u: get(u, "fscore"))
                long["FrameOK"] = long.FrameDiff.map(lambda v: v is not None and v <= frame_tol)
            else:
                long["FrameOK"] = None

            # cross-marketplace: is each image present (visually) in the other marketplaces for the same SellerSKU?
            hashes = {}
            for _, r in long[long.Loaded].iterrows():
                hashes.setdefault((r.SellerSKU, r.Marketplace), []).append(get(r.URL, "hash"))
            present = {mp: [] for mp in MPS}
            for _, r in long.iterrows():
                h = get(r.URL, "hash")
                for mp in MPS:
                    if mp not in cfg:
                        present[mp].append(None)
                    elif mp == r.Marketplace:
                        present[mp].append(True)
                    elif h is None:
                        present[mp].append(False)
                    else:
                        present[mp].append(any(ham(h, x) <= hash_tol for x in hashes.get((r.SellerSKU, mp), [])))
            for mp in MPS:
                long[f"In {mp}"] = present[mp]

            # master file-name match per SellerSKU
            if master is not None and m_sku and m_files:
                exp = {}
                for _, r in master.iterrows():
                    for c in m_files:
                        v = str(r[c]).strip()
                        if v:
                            exp.setdefault(str(r[m_sku]).strip(), set()).add(stem(fname(v) if v.startswith("http") else v))
                long["InMaster"] = long.apply(lambda r: stem(r.File) in exp.get(r.SellerSKU, set()), axis=1)
                long["SKUInMaster"] = long.SellerSKU.isin(exp.keys())
            status = None
            if frame is not None:
                ok = lambda u: get(u, "fscore") is not None and get(u, "fscore") <= frame_tol
                mframe = mlong.assign(F=mlong.URL.map(ok)).groupby("SellerSKU").F.any().to_dict()
                srows = []
                for (mp, sku), g in long.groupby(["Marketplace", "SellerSKU"], sort=False):
                    if frame_rule.startswith("Main"):
                        sub = g[g.Slot == "Main image"]
                        sub = g.iloc[:1] if sub.empty else sub
                        rep = bool(sub.FrameOK.any())
                    elif frame_rule.startswith("All"):
                        rep = bool(g.FrameOK.all())
                    else:
                        rep = bool(g.FrameOK.any())
                    if sku not in msk:
                        mf, cm = None, "Not available in master"
                    elif sku not in mframe:
                        mf, cm = None, "Master has no image"
                    else:
                        mf = bool(mframe[sku])
                        if mf and rep: cm = "All good"
                        elif mf and not rep: cm = "Frame not updated in marketplace"
                        elif rep: cm = "Frame in marketplace but not in master"
                        else: cm = "No frame in master or marketplace"
                    srows.append(dict(Marketplace=mp, PID=g.PID.iloc[0], SellerSKU=sku, Images=len(g),
                                      ImagesWithFrame=int(g.FrameOK.sum()), MarketplaceFrame=rep,
                                      MasterFrame=mf, Comment=cm))
                status = pd.DataFrame(srows)
            st.session_state["status"] = status
            st.session_state["res"] = long
            st.session_state["master_pid"] = ({str(r[m_sku]).strip(): str(r[m_pid]).strip() for _, r in master.iterrows()}
                                              if master is not None and m_sku and m_pid != "(none)" else {})
            st.session_state["master_exp"] = exp if master is not None and m_sku and m_files else None
            st.success("Done. Open the Results tab.")

    # ---------------------------------------------------------------- tab 4
    with tab_res:
        res = st.session_state.get("res")
        if res is None:
            st.info("Run QC first.")
        else:
            other = [f"In {m}" for m in MPS if f"In {m}" in res and res[f"In {m}"].notna().any()]
            checks = ["Loaded", "SizeOK"] + (["FrameOK"] if res.FrameOK.notna().any() else []) + other \
                     + (["InMaster"] if "InMaster" in res else [])
            res["PASS"] = res[checks].fillna(True).all(axis=1)

            a, b, c = st.columns(3)
            a.metric("Images checked", len(res))
            b.metric("Pass", int(res.PASS.sum()))
            c.metric("Fail", int((~res.PASS).sum()))

            stt = st.session_state.get("status")
            if stt is None:
                st.info("Upload a sample frame in the sidebar and re-run to get the frame status.")
            else:
                st.subheader("Frame status (PID-wise)")
                st.write(stt.Comment.value_counts().rename("SKUs").to_frame())
                opts = sorted(stt.Comment.unique())
                fil = st.multiselect("Show comments", opts, default=opts)
                st.dataframe(stt[stt.Comment.isin(fil)])

            st.subheader("Per product (PID / SellerSKU)")
            grp = res.groupby(["SellerSKU", "Marketplace"]).agg(
                PID=("PID", "first"), Images=("URL", "count"), Failed=("PASS", lambda s: int((~s).sum()))).reset_index()
            st.dataframe(grp)

            st.subheader("Compare by SellerSKU -> Product ID (Master vs Lazada / Shopee / TikTok)")
            cmp = pd.DataFrame({"SellerSKU": sorted(res.SellerSKU.unique())})
            mpid = st.session_state.get("master_pid", {})
            if mpid:
                cmp["Master PID"] = cmp.SellerSKU.map(mpid)
            for mp in MPS:
                sub = res[res.Marketplace == mp]
                if sub.empty:
                    continue
                cmp[f"{mp} PID"] = cmp.SellerSKU.map(sub.groupby("SellerSKU").PID.first())
                cmp[f"{mp} images"] = cmp.SellerSKU.map(sub.groupby("SellerSKU").size()).fillna(0).astype(int)
                cmp[f"{mp} failed"] = cmp.SellerSKU.map(sub.groupby("SellerSKU").PASS.apply(lambda x: int((~x).sum()))).fillna(0).astype(int)
            pidcols = [c for c in cmp.columns if c.endswith("PID")]
            cmp["PID mismatch"] = cmp[pidcols].apply(lambda r: len({v for v in r if isinstance(v, str) and v}) > 1, axis=1)
            st.dataframe(cmp)

            st.subheader("Image detail")
            f1, f2, f3 = st.columns(3)
            mpf = f1.multiselect("Marketplace", MPS, default=[m for m in MPS if m in cfg])
            slotf = f2.multiselect("Slot", sorted(res.Slot.unique()))
            onlyfail = f3.checkbox("Only failures", True)
            v = res[res.Marketplace.isin(mpf)]
            if slotf: v = v[v.Slot.isin(slotf)]
            if onlyfail: v = v[~v.PASS]
            st.dataframe(v.drop(columns=["Column"]),
                         column_config={"URL": st.column_config.LinkColumn("URL")})

            if st.checkbox("Preview first 24 images of this view"):
                cols = st.columns(6)
                for i, (_, r) in enumerate(v.head(24).iterrows()):
                    cols[i % 6].image(r.URL, caption=f"{r.Marketplace} | {r.SellerSKU} | {r.Slot}")

            # SKUs in master missing from marketplaces
            exp = st.session_state.get("master_exp")
            if exp:
                miss = [(s, mp) for s in exp for mp in cfg if s not in set(res[res.Marketplace == mp].SellerSKU)]
                if miss:
                    st.subheader("Master SellerSKUs missing in a marketplace")
                    st.dataframe(pd.DataFrame(miss, columns=["SellerSKU", "Marketplace"]))

            buf = io.BytesIO()
            with pd.ExcelWriter(buf, engine="openpyxl") as w:
                res.to_excel(w, sheet_name="All images", index=False)
                res[~res.PASS].to_excel(w, sheet_name="Failures", index=False)
                grp.to_excel(w, sheet_name="By product", index=False)
                cmp.to_excel(w, sheet_name="SKU-PID compare", index=False)
                if stt is not None:
                    stt.to_excel(w, sheet_name="Frame status", index=False)
            st.download_button("Export to Excel", buf.getvalue(), "image_qc_results.xlsx")


# ================= Frame Validation



K = "fv_"
URL_RE = re.compile(r"(?:https?:)?//[^\s,;|\"']+")

# ------------------------------------------------------------------ reading
def fv_strip_views(data):
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zi, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zo:
        for n in zi.namelist():
            d = zi.read(n)
            if n.startswith("xl/worksheets/") and n.endswith(".xml"):
                d = re.sub(rb"<(\w+:)?sheetViews>.*?</(\w+:)?sheetViews>", b"", d, flags=re.S)
            zo.writestr(n, d)
    return out.getvalue()

def _excel(f, sheet=None):
    f.seek(0)
    data = f.read()
    try:
        x = pd.ExcelFile(io.BytesIO(data))
    except Exception:
        data = fv_strip_views(data)
        x = pd.ExcelFile(io.BytesIO(data))
    return data, x.sheet_names

def fv_read_any(f, sheet=None):
    f.seek(0)
    if f.name.lower().endswith(".csv"):
        try:
            return pd.read_csv(f, dtype=str).fillna("")
        except UnicodeDecodeError:
            f.seek(0)
            return pd.read_csv(f, dtype=str, encoding="latin-1").fillna("")
    data, _ = _excel(f)
    try:
        return pd.read_excel(io.BytesIO(data), sheet_name=sheet or 0, dtype=str).fillna("")
    except Exception:  # invalid <sheetViews> (activePane) is only hit while reading rows
        return pd.read_excel(io.BytesIO(fv_strip_views(data)), sheet_name=sheet or 0, dtype=str).fillna("")

def fv_find_col(cols, *keys):
    for k in keys:
        for c in cols:
            if k in re.sub(r"[^a-z0-9]", "", str(c).lower()):
                return c
    return None

def fv_image_cols(cols):
    return [c for c in cols if re.search(r"image|img|photo|picture|url", str(c), re.I)]

def urls_in(cell):
    out = []
    for u in URL_RE.findall(str(cell)):
        out.append("https:" + u if u.startswith("//") else u)
    return out

def source_block(label, key):
    f = st.file_uploader(label, type=["xlsx", "csv"], key=K + key)
    if f is None:
        return None
    sheet = None
    if f.name.lower().endswith("xlsx"):
        names = _excel(f)[1]
        sheet = st.selectbox("Sheet", names, key=K + key + "sh",
                             index=names.index("template") if "template" in names else 0)
    df = fv_read_any(f, sheet)
    cols = list(df.columns)
    g = fv_find_col(cols, "sellersku", "sku")
    sku = st.selectbox("SellerSKU column", cols, key=K + key + "sku", index=cols.index(g) if g in cols else 0)
    opts = ["(none)"] + cols
    p = fv_find_col(cols, "productid", "itemid", "pid")
    pid = st.selectbox("Product ID column", opts, key=K + key + "pid", index=opts.index(p) if p in opts else 0)
    imgs = st.multiselect("Image URL columns", cols, default=fv_image_cols(cols), key=K + key + "img")
    return dict(df=df, sku=sku, pid=pid, imgs=imgs)

def collect(src):
    """Long table SellerSKU / PID / Column / URL from one report."""
    rows = []
    for _, r in src["df"].iterrows():
        sku = str(r[src["sku"]]).strip()
        if not sku:
            continue
        pid = str(r[src["pid"]]).strip() if src["pid"] != "(none)" else ""
        for c in src["imgs"]:
            for u in urls_in(r[c]):
                rows.append((sku, pid, c, u))
    return pd.DataFrame(rows, columns=["SellerSKU", "PID", "Column", "URL"])

# ------------------------------------------------------------------ frame maths
S = 128

def _blur(a):
    im = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2))
    return np.asarray(im, dtype=np.float32)

def prep_frame(img, mode="Auto", border=0.12):
    """Returns (blurred rgb, mask of frame pixels, mode used).
    Auto: transparent frame -> alpha; frame on white -> non-white pixels; else outer border."""
    fr = img.convert("RGBA").resize((S, S))
    a = np.asarray(fr, dtype=np.float32)
    rgb, alpha = a[..., :3], a[..., 3]
    white = rgb.min(axis=2) >= 235
    if mode == "Auto":
        if (alpha <= 250).mean() > 0.05:
            mode = "Transparent"
        elif white.mean() >= 0.2:
            mode = "Non-white"
        else:
            mode = "Border"
    mask = None
    if mode == "Transparent":
        mask = alpha > 30
    elif mode == "Non-white":
        mask = (~white) & (alpha > 30)
    if mask is None or mask.mean() < 0.01:
        mode = "Border"
        b = max(2, int(S * border))
        mask = np.zeros((S, S), bool)
        mask[:b], mask[-b:], mask[:, :b], mask[:, -b:] = True, True, True, True
    return _blur(rgb), mask, mode

def score_pil(im, frames):
    """Mean abs colour difference (0-255) on the frame pixels; lowest over all sample frames."""
    arr = _blur(np.asarray(im.convert("RGB").resize((S, S)), dtype=np.float32))
    return min(float(np.abs(arr[m] - rgb[m]).mean()) for rgb, m, _ in frames)

def fv_analyse(url, frames):
    """Download one image, return only its frame score (the image itself is discarded)."""
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        if len(r.content) > 25_000_000:
            return None
        im = Image.open(io.BytesIO(r.content))
        im.draft("RGB", (600, 600))
        return score_pil(im, frames)
    except Exception:
        return None

def join(urls):
    return "\n".join(dict.fromkeys(urls))

def calibrate(url, frames, tol):
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        im = Image.open(io.BytesIO(r.content)).convert("RGB")
    except Exception:
        st.error("Could not load that image URL.")
        return
    sc = score_pil(im, frames)
    cols = st.columns(1 + len(frames))
    cols[0].image(im, caption="Report image", width=220)
    for c, (_, m, mode) in zip(cols[1:], frames):
        c.image(Image.fromarray(m.astype(np.uint8) * 255), caption=f"Frame pixels compared ({mode})", width=220)
    if sc <= tol:
        st.success(f"Frame detected. Difference {sc:.1f} <= limit {tol}.")
    else:
        st.warning(f"Frame NOT detected. Difference {sc:.1f} > limit {tol}. "
                   f"If this image really has the frame, raise the limit to about {sc * 1.2:.0f}, "
                   f"or change 'Frame area'.")

# ------------------------------------------------------------------ UI
def render():
    st.header("Frame Validation (Sample Frame Validation)")
    st.caption("Checks every image of every SKU/PID in Sales Info and Stock & Price against the sample frame, "
               "and cross-verifies with the Media Data file.")
    t_media, t_frame, t_rep, t_run = st.tabs(
        ["1. Media Data", "2. Sample frame", "3. Reports", "4. Run & results"])

    with t_media:
        st.subheader("Media Data (master)")
        st.caption("Upload the media data file with SellerSKU and image URL columns.")
        media = source_block("Media Data file", "media")

    with t_frame:
        st.subheader("Sample frame")
        frame_files = st.file_uploader("Sample frame image(s)", type=["png", "jpg", "jpeg", "webp"],
                                       accept_multiple_files=True, key=K + "frames")
        c1, c2, c3 = st.columns(3)
        area = c1.selectbox("Frame area", ["Auto", "Transparent", "Non-white", "Border"], key=K + "area",
                            help="Auto: transparent frame -> drawn pixels; frame on white -> non-white pixels; "
                                 "otherwise the outer border.")
        border = c2.slider("Border thickness % (Border mode)", 3, 30, 12, key=K + "bd") / 100
        tol = c3.slider("Frame max difference (higher = more tolerant)", 5, 100, 35, key=K + "tol")
        frames = [prep_frame(Image.open(f), area, border) for f in frame_files] if frame_files else []
        if frames:
            st.caption("Mode used: " + ", ".join(m for _, _, m in frames))
        with st.expander("Test / calibrate on one image"):
            st.caption("Paste the URL of a report image that DOES have the frame to see the score "
                       "and set the limit correctly.")
            turl = st.text_input("Image URL", key=K + "turl")
            if st.button("Test this image", key=K + "test"):
                if frames and turl.strip():
                    calibrate(turl.strip(), frames, tol)
                else:
                    st.error("Upload a sample frame and paste an image URL.")

    with t_rep:
        a, b = st.columns(2)
        with a:
            st.subheader("Sales Info")
            sales = source_block("Sales Info report", "sales")
        with b:
            st.subheader("Stock & Price")
            sp = source_block("Stock and Price report", "sp")

    with t_run:
        workers = st.slider("Download threads", 2, 32, 12, key=K + "thr")
        if st.button("Run Frame Validation", type="primary", key=K + "run"):
            if not frames:
                st.error("Upload at least one sample frame image (tab 2)."); st.stop()
            if not (sales or sp):
                st.error("Upload the Sales Info and/or Stock & Price report (tab 3)."); st.stop()
            if media is None:
                st.error("Upload the Media Data file (tab 1)."); st.stop()

            empty = pd.DataFrame(columns=["SellerSKU", "PID", "Column", "URL"])
            si = collect(sales) if sales else empty
            spl = collect(sp) if sp else empty
            md = collect(media)
            key = lambda s: str(s).strip().upper()
            for d in (si, spl, md):
                d["K"] = d.SellerSKU.map(key)

            urls = list(set(si.URL) | set(spl.URL) | set(md.URL))
            if not urls:
                st.error("No image URLs found. Check the image URL columns."); st.stop()
            prog = st.progress(0.0, text="Downloading and checking images...")
            score = {}
            with ThreadPoolExecutor(workers) as ex:
                for i, (u, sc) in enumerate(zip(urls, ex.map(lambda u: fv_analyse(u, frames), urls)), 1):
                    score[u] = sc
                    prog.progress(i / len(urls))
            prog.empty()
            has = lambda u: score.get(u) is not None and score[u] <= tol

            msk = set(media["df"][media["sku"]].map(key))
            skus = {}
            for src in (sales, sp):
                if src:
                    pids = (src["df"][src["pid"]].astype(str).str.strip()
                            if src["pid"] != "(none)" else [""] * len(src["df"]))
                    for s_, p in zip(src["df"][src["sku"]].astype(str).str.strip(), pids):
                        if s_:
                            skus.setdefault(key(s_), [s_, ""])
                            if p and not skus[key(s_)][1]:
                                skus[key(s_)][1] = p

            rows, detail = [], []
            for k, (sku, pid) in skus.items():
                su = list(dict.fromkeys(si[si.K == k].URL))
                pu = list(dict.fromkeys(spl[spl.K == k].URL))
                allu = list(dict.fromkeys(su + pu))
                framed = sum(has(u) for u in allu)
                mu = list(dict.fromkeys(md[md.K == k].URL))
                if k not in msk:
                    mf = "Not in master"
                elif not mu:
                    mf = "No image in master"
                else:
                    mf = "Yes" if any(has(u) for u in mu) else "No"

                if mf == "Not in master":
                    st_, cm = "Not in master", "Not available in master"
                elif mf == "No image in master":
                    st_, cm = "Cannot verify", "Not available in master"
                elif mf == "No":
                    st_, cm = "Mismatch", "Frame mismatch"
                elif allu and framed == len(allu):
                    st_, cm = "Updated", "All good"
                elif framed == 0:
                    st_, cm = "Not updated", "Not updated frame"
                else:
                    st_, cm = "Partial", "Frame mismatch"

                if su and pu:
                    same = "Same" if set(su) == set(pu) else "Different"
                else:
                    same = "Only in Sales Info" if su else ("Only in Stock & Price" if pu else "No image")
                rows.append({"PID": pid, "SellerSKU": sku,
                             "Image URL - Sales Info": join(su),
                             "Image URL - Stock and Price Report": join(pu),
                             "Media Data frame availability": mf,
                             "Frame validation status": st_,
                             "Validation comment": cm,
                             "Images with frame": f"{framed}/{len(allu)}",
                             "Sales Info vs Stock&Price URLs": same})
                for src_name, lst in (("Sales Info", su), ("Stock and Price", pu), ("Media Data", mu)):
                    for u in lst:
                        detail.append({"PID": pid, "SellerSKU": sku, "Source": src_name, "URL": u,
                                       "Frame diff": None if score.get(u) is None else round(score[u], 1),
                                       "Frame matched": has(u) if score.get(u) is not None else "Image not loaded"})
            st.session_state[K + "res"] = pd.DataFrame(rows)
            st.session_state[K + "det"] = pd.DataFrame(detail)

        res = st.session_state.get(K + "res")
        if res is None:
            st.info("Upload the files in tabs 1-3, then press Run.")
            return
        det = st.session_state[K + "det"]
        st.subheader("Result")
        st.write(res["Validation comment"].value_counts().rename("SKUs").to_frame())
        opts = sorted(res["Validation comment"].unique())
        pick = st.multiselect("Show comments", opts, default=opts, key=K + "filter")
        st.dataframe(res[res["Validation comment"].isin(pick)])
        with st.expander("Image-level detail (frame difference per image)", expanded=False):
            st.dataframe(det)

        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as w:
            res.to_excel(w, sheet_name="Frame validation", index=False)
            det.to_excel(w, sheet_name="Image detail", index=False)
            for ws in w.book.worksheets:
                for col in ws.columns:
                    ws.column_dimensions[col[0].column_letter].width = 28
        st.download_button("Download Excel report", buf.getvalue(), "frame_validation.xlsx", key=K + "dl")


# ================================================================ Frame QC (multi-marketplace)
QC_MPS = ["Shopee", "TikTok", "Lazada", "Zalora", "Shopify", "Other"]
QC_NAME_RULES = [("Shopee", ("shopee", "mass_update", "basic_info", "media_info", "sales_info")), ("TikTok", ("tiktok", "batchedit")),
                 ("Lazada", ("lazada", "pricestock")), ("Zalora", ("zalora", "sellerstock", "sellerstatus")),
                 ("Shopify", ("shopify", "products_export", "d2c"))]
FILL = {"g": "C6EFCE", "r": "FFC7CE", "o": "F4B183", "y": "FFF2A8"}

def qc_color(v):
    v = str(v)
    if v in {"Frame Available", "Frame Present", "Available", "Accessible"}: return "g"
    if v in {"Pending Verification", "Cannot Verify"}: return "y"
    if v == "Frame Missing – Link Not Accessible" or v == "Not Accessible" or v.startswith("Partially Accessible"): return "o"
    if v in {"Frame Missing", "Master Not Available", "Not Available", "SKU Not Found", "No Image Link"}: return "r"
    return None

def qc_detect_mp(name, cols):
    n = name.lower()
    for mp, keys in QC_NAME_RULES:
        if any(k in n for k in keys):
            return mp
    c = " ".join(str(x).lower() for x in cols)
    flat = re.sub(r"[^a-z0-9]", "", c)
    if "et_title" in c: return "Shopee"
    if "variant sku" in c or "image src" in c: return "Shopify"
    if "shopsku" in flat: return "Lazada"
    if "seller_sku" in c and "product_id" in c: return "TikTok"
    return "Other"

def qc_guess_img(df):
    cols = [c for c in df.columns if re.search(r"image|img|photo|picture", str(c), re.I)]
    if cols:
        return cols
    return [c for c in df.columns if df[c].astype(str).str.contains(r"https?://.*\.(?:jpe?g|png|webp)", case=False, regex=True).mean() > 0.2]

@st.cache_data(show_spinner=False, max_entries=30)
def qc_load(name, data, sheet):
    f = io.BytesIO(data)
    f.name = name
    return fv_read_any(f, sheet)

@st.cache_data(show_spinner=False, max_entries=30)
def qc_sheets(name, data):
    f = io.BytesIO(data)
    return _excel(f)[1]

def qc_analyse(url, frames):
    """loaded = URL returns a decodable image; score = frame difference (None if no sample frame)."""
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        if len(r.content) > 25_000_000:
            return dict(loaded=False, score=None)
        im = Image.open(io.BytesIO(r.content))
        im.draft("RGB", (600, 600))
        im = im.convert("RGB")
        return dict(loaded=True, score=score_pil(im, frames) if frames else None)
    except Exception:
        return dict(loaded=False, score=None)

def qc_excel(sheets, summary, extra):
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        summary.to_excel(w, sheet_name="QC Summary", index=False)
        for name, d in sheets.items():
            d.to_excel(w, sheet_name=name[:31], index=False)
        if extra is not None and len(extra):
            extra.to_excel(w, sheet_name="Master SKU Not Found", index=False)
        from openpyxl.styles import PatternFill, Font
        for ws in w.book.worksheets:
            ws.freeze_panes = "A2"
            heads = {c.value: c.column for c in ws[1]}
            for c in ws[1]:
                c.font = Font(bold=True)
                ws.column_dimensions[c.column_letter].width = 46 if "URL" in str(c.value) or "Comment" in str(c.value) else 22
            for col in ("Image Accessibility", "Frame Validation Status", "Master Image Status", "QC Comments"):
                if col in heads:
                    for row in ws.iter_rows(min_row=2, min_col=heads[col], max_col=heads[col]):
                        k = qc_color(row[0].value)
                        if k:
                            row[0].fill = PatternFill("solid", fgColor=FILL[k])
    return buf.getvalue()

QC_TYPES = ["Basic Info", "Media", "Sales Info (ignored)"]
IGN = QC_TYPES[2]

def qc_name_type(name):
    n = name.lower()
    if re.search(r"sales?[ _-]?info|pricestock|stock[ _-]?(and|&)?[ _-]?price|sellerstock|sellerstatus|inventory", n):
        return IGN
    if "media" in n:
        return "Media"
    if "basic" in n:
        return "Basic Info"
    return None

def qc_struct_type(df):
    if qc_guess_img(df):
        return "Media"
    flat = re.sub(r"[^a-z0-9 ]", "", " ".join(str(c).lower() for c in df.columns))
    return IGN if re.search(r"price|stock|quantity", flat) else "Basic Info"

def qc_find_sku(cols):
    return find_col(cols, "sellersku", "variationsku", "parentsku", "sku")

def qc_compute(cfgs, master, frames, fsig, tol, workers):
    key = lambda x: str(x).strip().upper()
    # ---- rows from every Basic Info / Media file, per marketplace (marketplaces are never mixed)
    rows = {}
    for c in cfgs:
        df = c["df"]
        hcol = next((x for x in df.columns if str(x).strip().lower() == "handle"), None)
        row_urls = [[u for col in c["imgs"] for u in urls_in(r[col])] for _, r in df.iterrows()]
        hurls = {}
        if hcol:
            for (_, r), us in zip(df.iterrows(), row_urls):
                hurls.setdefault(str(r[hcol]).strip(), []).extend(us)
        for (_, r), us in zip(df.iterrows(), row_urls):
            if hcol:
                us = us + hurls.get(str(r[hcol]).strip(), [])
            rows.setdefault(c["mp"], []).append(dict(
                sku=str(r[c["sku"]]).strip() if c["sku"] != "(none)" else "",
                pid=str(r[c["pid"]]).strip() if c["pid"] != "(none)" else "",
                name=str(r[c["name"]]).strip() if c["name"] != "(none)" else "",
                urls=list(dict.fromkeys(us)), file=c["file"]))

    recs, blanks = {}, {}
    for mp, rs in rows.items():
        if not any(r["sku"] for r in rs):             # no SKU in any file of this marketplace
            for r in rs:
                r["sku"] = r["pid"]
        pid2sku = {}
        for r in rs:                                  # Product ID -> SKU(s), learned from Basic Info / Media
            if r["sku"] and r["pid"]:
                lst = pid2sku.setdefault(r["pid"], [])
                if r["sku"] not in lst:
                    lst.append(r["sku"])
        def add(sku, pid, name, us, file):
            d = recs.setdefault(mp, {}).setdefault(key(sku), dict(sku=sku, pid=pid, name="", urls=[], file=file))
            d["urls"] = list(dict.fromkeys(d["urls"] + us))
            d["pid"] = d["pid"] or pid
            d["name"] = d["name"] or name
            if file not in d["file"]:
                d["file"] += ", " + file
        for r in rs:
            if r["sku"]:
                add(r["sku"], r["pid"], r["name"], r["urls"], r["file"])
            elif r["pid"] and pid2sku.get(r["pid"]):
                for sku in pid2sku[r["pid"]]:          # product-level images apply to all its SKUs
                    add(sku, r["pid"], r["name"], r["urls"], r["file"])
            elif r["urls"] or r["pid"]:
                blanks.setdefault(mp, []).append(dict(sku="(blank)", pid=r["pid"], name=r["name"],
                                                      urls=r["urls"], file=r["file"]))

    mrec, msk = {}, set()
    if master is not None:
        msk = set(master["df"][master["sku"]].map(key))
        for _, r in collect(master).iterrows():
            mrec.setdefault(key(r.SellerSKU), []).append(r.URL)

    urls = {u for m in recs.values() for d in m.values() for u in d["urls"]}
    urls |= {u for m in blanks.values() for d in m for u in d["urls"]}
    urls |= {u for us in mrec.values() for u in us}
    cache = st.session_state.setdefault("qc_info", {})
    todo = [u for u in urls if (fsig, u) not in cache]
    if todo:
        prog = st.progress(0.0, text=f"Opening {len(todo)} image links...")
        with ThreadPoolExecutor(workers) as ex:
            for i, (u, r_) in enumerate(zip(todo, ex.map(lambda u: qc_analyse(u, frames), todo)), 1):
                cache[(fsig, u)] = r_
                if i % 20 == 0 or i == len(todo):
                    prog.progress(i / len(todo))
        prog.empty()
    info = {u: cache[(fsig, u)] for u in urls}

    detail = []

    def judge(mp, d, k):
        us = d["urls"]
        ok = [u for u in us if info[u]["loaded"]]
        bad = [u for u in us if not info[u]["loaded"]]
        fr = [u for u in ok if frames and info[u]["score"] is not None and info[u]["score"] <= tol]
        if not us: fs = "Missing"
        elif fr: fs = "Available"
        elif not ok: fs = "Broken"
        elif not frames: fs = "Pending Verification"
        else: fs = "Missing"
        if master is None: ms = "Pending Verification"
        elif k is None or k not in msk: ms = "Not Available"
        elif any(info[u]["loaded"] for u in mrec.get(k, [])): ms = "Available"
        else: ms = "Pending Verification"
        if k is None: cm, fin = "SKU Not Found", "Fail"
        elif fs == "Available": cm, fin = "Frame Available", "Pass"
        elif fs == "Broken": cm, fin = "Frame Missing – Link Not Accessible", "Fail"
        elif fs == "Pending Verification": cm, fin = "Pending Verification", "Pending Verification"
        elif ms == "Available": cm, fin = "Frame Missing", "Fail"
        elif ms == "Not Available": cm, fin = "Master Not Available", "Fail"
        else: cm, fin = "Pending Verification", "Pending Verification"
        if not us: acc = "No Image Link"
        elif not bad: acc = "Accessible"
        elif not ok: acc = "Not Accessible"
        else: acc = f"Partially Accessible ({len(ok)}/{len(us)})"
        if fr: fvs = "Frame Present"
        elif not us: fvs = "Frame Missing"
        elif not ok or not frames: fvs = "Cannot Verify"
        else: fvs = "Frame Missing"
        for u in us:
            sc = info[u]["score"]
            detail.append({"Marketplace": mp, "SKU": d["sku"], "PID": d["pid"], "Image URL": u,
                           "Image Accessibility": "Accessible" if info[u]["loaded"] else "Not Accessible",
                           "Frame difference": None if sc is None else round(sc, 1),
                           "Frame Validation Status": "Frame Present" if u in fr else (
                               "Cannot Verify" if (not info[u]["loaded"] or not frames) else "Frame Missing"),
                           "Source file": d["file"]})
        return {"Marketplace": mp, "SKU": d["sku"], "Product Name": d["name"],
                "Image URL": (fr[0] if fr else (us[0] if us else "")),
                "Image Accessibility": acc, "Frame Validation Status": fvs,
                "Master Image Status": ms, "QC Comments": cm,
                "PID": d["pid"], "Images checked": len(us), "Images with frame": len(fr),
                "Broken links": "\n".join(bad), "Source file": d["file"]}

    sheets, seen = {}, set()
    for mp in sorted(set(recs) | set(blanks), key=QC_MPS.index):
        r_ = [judge(mp, d, k) for k, d in recs.get(mp, {}).items()]
        r_ += [judge(mp, d, None) for d in blanks.get(mp, [])]
        sheets[mp] = pd.DataFrame(r_)
        seen |= set(recs.get(mp, {}))
    cats = {"Frame Available": "Frame Available", "Frame Missing": "Frame Missing",
            "Master Not Available": "Master Not Available", "Frame Missing – Link Not Accessible": "Broken Image Links",
            "Pending Verification": "Pending Verification", "SKU Not Found": "SKU Not Found"}
    srows = []
    for mp, d in sheets.items():
        r_ = {"Marketplace": mp, "Total SKUs checked": len(d)}
        for cm, lab in cats.items():
            r_[lab] = int((d["QC Comments"] == cm).sum())
        srows.append(r_)
    summ = pd.DataFrame(srows)
    if len(summ):
        tot = {"Marketplace": "ALL MARKETPLACES"}
        tot.update({c: int(summ[c].sum()) for c in summ.columns if c != "Marketplace"})
        summ = pd.concat([summ, pd.DataFrame([tot])], ignore_index=True)
    out_sheets = dict(sheets)
    out_sheets["All Marketplaces"] = pd.concat(sheets.values(), ignore_index=True) if sheets else pd.DataFrame()
    out_sheets["Image Detail"] = pd.DataFrame(detail)
    extra = None
    if master is not None:
        miss = [str(x).strip() for x in master["df"][master["sku"]] if str(x).strip() and key(x) not in seen]
        extra = pd.DataFrame({"SKU": miss, "QC Comments": "SKU Not Found",
                              "Note": "In master but not in any uploaded Basic Info / Media file"})
    return dict(sheets=out_sheets, summary=summ, extra=extra, xlsx=qc_excel(out_sheets, summ, extra))

def render_qc():
    import hashlib
    st.header("Frame QC - Basic Info & Media files")
    st.caption("Upload Basic Info and Media files of any marketplaces. File type and marketplace are detected "
               "automatically, Sales Info files are ignored, and QC starts as soon as files are uploaded.")
    t_files, t_master, t_frame, t_run = st.tabs(
        ["1. Basic Info / Media files", "2. Master images", "3. Sample frame", "4. QC results"])

    cfgs, overview = [], []
    with t_files:
        files = st.file_uploader("Basic Info and Media files (select several at once)", type=["xlsx", "csv"],
                                 accept_multiple_files=True, key="qc_files")
        for i, f in enumerate(files or []):
            k = f"qc{i}_{f.name}_"
            data = f.getvalue()
            with st.expander(f.name, expanded=False):
                sheet = None
                if f.name.lower().endswith("xlsx"):
                    names = qc_sheets(f.name, data)
                    di = next((j for j, n in enumerate(names) if "template" in n.lower()), 0)
                    sheet = st.selectbox("Sheet", names, index=di, key=k + "sh")
                t0, df = qc_name_type(f.name), None
                if t0 is None:
                    df = qc_load(f.name, data, sheet)
                    t0 = qc_struct_type(df)
                ftype = st.selectbox("File type (auto-detected)", QC_TYPES, index=QC_TYPES.index(t0), key=k + "ty")
                if ftype == IGN:
                    st.info("Sales Info / Stock & Price files are ignored.")
                    overview.append(dict(File=f.name, Type=ftype, Marketplace="-", Rows="-", Status="Ignored"))
                    continue
                if df is None:
                    df = qc_load(f.name, data, sheet)
                cols = list(df.columns)
                mp0 = qc_detect_mp(f.name, cols)
                mp = st.selectbox("Marketplace (auto-detected)", QC_MPS, index=QC_MPS.index(mp0), key=k + "mp")
                opts = ["(none)"] + cols
                p = find_col(cols, "productid", "itemid", "pid")
                pid_c = st.selectbox("Product ID column", opts, index=opts.index(p) if p in opts else 0, key=k + "pid")
                g = qc_find_sku(cols)
                if g is None:
                    st.info("No SKU column in this file - its images are linked to SKUs through Product ID "
                            "(using the Basic Info file of the same marketplace).")
                sku = st.selectbox("SKU column", opts, index=opts.index(g) if g in opts else 0, key=k + "sku")
                nm = find_col(cols, "productname", "itemname", "producttitle", "title", "name")
                name_c = st.selectbox("Product name column", opts, index=opts.index(nm) if nm in opts else 0, key=k + "nm")
                imgs = st.multiselect("Image URL columns (all are checked)", cols, default=qc_guess_img(df), key=k + "img")
                cfgs.append(dict(file=f.name, ftype=ftype, mp=mp, df=df, sku=sku, pid=pid_c, name=name_c, imgs=imgs))
                overview.append(dict(File=f.name, Type=ftype, Marketplace=mp, Rows=str(len(df)), Status=f"{len(imgs)} image columns"))
        if overview:
            st.dataframe(pd.DataFrame(overview))

    with t_master:
        st.subheader("Master image reference")
        st.caption("SKU + master image URL columns. Used to cross-check SKUs whose frame is missing.")
        master = source_block("Master Image file", "qcmaster")

    with t_frame:
        frame_files = st.file_uploader("Sample frame image(s)", type=["png", "jpg", "jpeg", "webp"],
                                       accept_multiple_files=True, key="qc_frames")
        c1, c2, c3 = st.columns(3)
        area = c1.selectbox("Frame area", ["Auto", "Transparent", "Non-white", "Border"], key="qc_area")
        border = c2.slider("Border thickness % (Border mode)", 3, 30, 12, key="qc_bd") / 100
        tol = c3.slider("Frame max difference (higher = more tolerant)", 5, 100, 35, key="qc_tol")
        frames = [prep_frame(Image.open(f), area, border) for f in frame_files] if frame_files else []
        if frames:
            st.caption("Mode used: " + ", ".join(m for _, _, m in frames))
        with st.expander("Test / calibrate on one image"):
            turl = st.text_input("URL of an image that has the frame", key="qc_turl")
            if st.button("Test this image", key="qc_test"):
                if frames and turl.strip():
                    calibrate(turl.strip(), frames, tol)
                else:
                    st.error("Upload a sample frame and paste an image URL.")

    with t_run:
        workers = st.slider("Download threads", 2, 32, 12, key="qc_thr")
        if st.button("Re-check all links", key="qc_redo"):
            st.session_state["qc_info"] = {}
            st.session_state.pop("qc_sig", None)
        if not cfgs:
            st.info("Upload Basic Info and/or Media files in tab 1 - QC starts automatically.")
            return
        hsh = lambda d: int(pd.util.hash_pandas_object(d, index=False).sum() % (10 ** 12))
        fsig = hashlib.md5(b"".join(f.getvalue() for f in frame_files) + f"{area}{border}".encode()).hexdigest() if frames else "none"
        sig = repr(([(c["file"], c["ftype"], c["mp"], c["sku"], c["pid"], c["name"], tuple(c["imgs"]), hsh(c["df"])) for c in cfgs],
                    (hsh(master["df"]), master["sku"], tuple(master["imgs"])) if master else None, fsig, tol))
        if st.session_state.get("qc_sig") != sig:
            st.session_state["qc_out"] = qc_compute(cfgs, master, frames, fsig, tol, workers)
            st.session_state["qc_sig"] = sig
        out = st.session_state["qc_out"]
        if master is None:
            st.warning("No master image file uploaded (tab 2) - missing frames are shown as Pending Verification.")
        if not frames:
            st.warning("No sample frame uploaded (tab 3) - available images are shown as Pending Verification.")
        st.subheader("QC Summary")
        st.dataframe(out["summary"])
        st.download_button("Download consolidated Excel report", out["xlsx"], "frame_qc_report.xlsx", key="qc_dl")
        pick = st.selectbox("View marketplace", list(out["sheets"]), key="qc_view")
        d = out["sheets"][pick]
        if len(d):
            f_ = st.multiselect("QC Comments", sorted(d["QC Comments"].unique()),
                                default=sorted(d["QC Comments"].unique()), key="qc_flt")
            d = d[d["QC Comments"].isin(f_)]
            cols_ = ["Image Accessibility", "Frame Validation Status", "Master Image Status", "QC Comments"]
            st.dataframe(d.style.apply(lambda col: [
                f"background-color: #{FILL[qc_color(v)]}; color: #000" if qc_color(v) else "" for v in col], subset=cols_))
            if "Image URL" in d.columns and st.checkbox("Show image previews for visual check (first 12 rows)", key="qc_prev"):
                cols_prev = st.columns(4)
                for i_, (_, r_) in enumerate(d[d["Image URL"] != ""].head(12).iterrows()):
                    cols_prev[i_ % 4].image(r_["Image URL"], caption=f'{r_["SKU"]}: {r_["QC Comments"]}')
        if out["extra"] is not None and len(out["extra"]):
            with st.expander(f"{len(out['extra'])} master SKUs not found in any uploaded file"):
                st.dataframe(out["extra"])


# ================================================================ mode switch
mode = st.sidebar.radio("Mode", ["Marketplace Image QC", "Frame Validation", "Frame QC (Basic Info + Media)"], key="mode")
st.sidebar.divider()
if mode == "Frame Validation":
    render()
elif mode.startswith("Frame QC"):
    render_qc()
else:
    image_qc_page()
