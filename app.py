import io, re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, unquote

import pandas as pd
import requests
import streamlit as st
from PIL import Image

st.set_page_config(page_title="Marketplace Image QC", layout="wide")
st.title("Marketplace Image QC (Lazada / Shopee / TikTok)")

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
                    fscore=frame_score(small, frame) if frame is not None else None)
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

# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("QC rules")
    frame_file = st.file_uploader("Sample frame (PNG with transparency best)", type=["png", "jpg", "jpeg", "webp"])
    frame_tol = st.slider("Frame max difference (0-255, lower = stricter)", 5, 80, 30)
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
        frame = Image.open(frame_file).convert("RGBA").resize((256, 256)) if frame_file else None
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
