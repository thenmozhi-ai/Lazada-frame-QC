import io

import pandas as pd
import streamlit as st

import qc_core as qc

st.set_page_config(page_title="Marketplace Image QC", layout="wide")
st.title("Marketplace Image QC (Lazada / Shopee)")
st.caption("Upload the Lazada export, pull image URLs by SKU, auto-check each image, then review and export.")

# ---------------- sidebar: rules ----------------
with st.sidebar:
    st.header("QC rules")
    platform = st.selectbox("Preset", list(qc.PRESETS))
    p = qc.PRESETS[platform]
    min_px = st.number_input("Min size (px, shortest side)", 100, 3000, p["min_px"], 50)
    fill = st.slider("Min product fill of frame", 0.2, 1.0, float(p["fill"]), 0.05)
    white_thr = st.slider("White threshold (0-255)", 200, 255, 240)
    st.divider()
    st.subheader("Frame check (optional)")
    frame_file = st.file_uploader("Frame overlay PNG (with transparency)", type=["png"])
    frame_tol = st.slider("Frame match tolerance", 5, 60, 25,
                          help="Mean colour difference allowed where the frame should be.")
    st.divider()
    workers = st.slider("Parallel downloads", 1, 16, 8)

rules = {"min_px": min_px, "fill": fill, "white_thr": white_thr, "frame_tol": frame_tol}
frame_png = frame_file.getvalue() if frame_file else None

# ---------------- step 1: upload ----------------
st.header("1. Upload files")
c1, c2 = st.columns(2)
export_file = c1.file_uploader("Lazada export (.xlsx, sheet 'template')", type=["xlsx"])
media_file = c2.file_uploader("Media-data CSV (optional, SKU -> image URL)", type=["csv"])

if not export_file:
    st.info("Upload the Lazada export to start.")
    st.stop()

df = qc.load_export(export_file)
st.write(f"Loaded **{len(df):,}** products.")

# ---------------- step 2: choose columns ----------------
st.header("2. Choose what to check")
id_defaults = [c for c in ["Product ID", "Product Name", "status", "SellerSKU"] if c in df.columns]
id_cols = st.multiselect("Identifier columns to keep", df.columns.tolist(), default=id_defaults)

if media_file:
    media = pd.read_csv(media_file, dtype=str)
    m1, m2, m3 = st.columns(3)
    sku_df = m1.selectbox("SKU column in export", df.columns,
                          index=list(df.columns).index("SellerSKU") if "SellerSKU" in df.columns else 0)
    sku_m = m2.selectbox("SKU column in media CSV", media.columns)
    url_m = m3.selectbox("Image URL column in media CSV", media.columns,
                         index=min(1, len(media.columns) - 1))
    df = qc.attach_media(df, media, sku_df, sku_m, url_m)
    st.caption("Image URLs matched by SKU (first match wins, like VLOOKUP).")

img_cols_all = qc.image_columns(df) + (["Variation Image"] if "Variation Image" in df.columns else [])
img_cols = st.multiselect("Image columns to check", img_cols_all, default=img_cols_all[:1])

if "status" in df.columns:
    statuses = sorted(df["status"].dropna().unique())
    pick = st.multiselect("Only listings with status", statuses, default=[s for s in statuses if s == "active"] or statuses)
    df = df[df["status"].isin(pick)]

long = qc.to_long(df, img_cols, id_cols) if img_cols else pd.DataFrame()
st.write(f"**{len(long):,}** images ({long['Image URL'].nunique() if len(long) else 0:,} unique URLs) to check.")
limit = st.number_input("Limit (0 = all) - use a small number to test first", 0, 100000, 0)
if limit:
    long = long.head(limit)

# ---------------- step 3: run ----------------
st.header("3. Run checks")
if st.button("Run QC", type="primary", disabled=long.empty):
    bar = st.progress(0.0, text="Downloading and checking images...")
    res = qc.run_checks(long["Image URL"].tolist(), rules, frame_png, workers, lambda f: bar.progress(f))
    bar.empty()
    out = long.merge(res, on="Image URL", how="left")
    out["Manual QC"] = ""
    st.session_state["results"] = out

if "results" not in st.session_state:
    st.stop()

R = st.session_state["results"]
R["Final QC"] = R["Manual QC"].where(R["Manual QC"] != "", R["Auto QC"])

# ---------------- step 4: review ----------------
st.header("4. Review")
m = st.columns(4)
m[0].metric("Checked", len(R))
m[1].metric("Pass", int((R["Final QC"] == "PASS").sum()))
m[2].metric("Fail", int((R["Final QC"] == "FAIL").sum()))
m[3].metric("Error", int((R["Final QC"] == "ERROR").sum()))

f1, f2 = st.columns([1, 3])
view_f = f1.selectbox("Show", ["FAIL", "ERROR", "PASS", "All"])
reasons = sorted({r.strip() for s in R["Fail reasons"].fillna("") for r in s.split(",") if r.strip()})
reason_f = f2.multiselect("Fail reason contains", reasons)
V = R if view_f == "All" else R[R["Auto QC"] == view_f]
for r_ in reason_f:
    V = V[V["Fail reasons"].fillna("").str.contains(r_)]

tab_t, tab_g = st.tabs(["Table", "Gallery"])
with tab_t:
    page_size = 25
    pages = max(1, -(-len(V) // page_size))
    page = st.number_input("Page", 1, pages, 1)
    P = V.iloc[(page - 1) * page_size: page * page_size]
    show = ["Image URL"] + id_cols + ["Image Slot", "Width", "Height", "Fill %", "White bg %",
                                      "Auto QC", "Fail reasons", "Manual QC"]
    show = [c for c in dict.fromkeys(show) if c in P.columns]
    edited = st.data_editor(
        P[show], key=f"ed_{view_f}_{page}_{'|'.join(reason_f)}", hide_index=False,
        disabled=[c for c in show if c != "Manual QC"],
        column_config={
            "Image URL": st.column_config.ImageColumn("Preview", width="small"),
            "Manual QC": st.column_config.SelectboxColumn("Manual QC", options=["", "PASS", "FAIL"]),
        },
        row_height=90,
    )
    st.session_state["results"].loc[edited.index, "Manual QC"] = edited["Manual QC"]
    st.caption(f"{len(V):,} rows in this view. Set Manual QC to override the automatic result.")
with tab_g:
    G = V.head(40)
    cols = st.columns(5)
    for i, (_, r) in enumerate(G.iterrows()):
        with cols[i % 5]:
            st.image(r["Image URL"], use_container_width=True)
            st.caption(f"{r.get('SellerSKU', '')} | {r['Auto QC']}  \n{r.get('Fail reasons') or ''}")
    if len(V) > 40:
        st.caption(f"Showing first 40 of {len(V):,}. Use the filters above.")

# ---------------- step 5: export ----------------
st.header("5. Export")
R = st.session_state["results"]
R["Final QC"] = R["Manual QC"].where(R["Manual QC"] != "", R["Auto QC"])
buf = io.BytesIO()
with pd.ExcelWriter(buf, engine="openpyxl") as xw:
    R.to_excel(xw, sheet_name="QC Results", index=False)
    R.groupby("Final QC").size().rename("Images").reset_index().to_excel(xw, sheet_name="Summary", index=False)
d1, d2 = st.columns(2)
d1.download_button("Download Excel", buf.getvalue(), "image_qc_results.xlsx",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
d2.download_button("Download CSV", R.to_csv(index=False).encode("utf-8-sig"), "image_qc_results.csv", "text/csv")
import io

import pandas as pd
import streamlit as st

import qc_core as qc

st.set_page_config(page_title="Marketplace Image QC", layout="wide")
st.title("Marketplace Image QC (Lazada / Shopee)")
st.caption("Upload the Lazada export, pull image URLs by SKU, auto-check each image, then review and export.")

# ---------------- sidebar: rules ----------------
with st.sidebar:
    st.header("QC rules")
    platform = st.selectbox("Preset", list(qc.PRESETS))
    p = qc.PRESETS[platform]
    min_px = st.number_input("Min size (px, shortest side)", 100, 3000, p["min_px"], 50)
    fill = st.slider("Min product fill of frame", 0.2, 1.0, float(p["fill"]), 0.05)
    white_thr = st.slider("White threshold (0-255)", 200, 255, 240)
    st.divider()
    st.subheader("Frame check (optional)")
    frame_file = st.file_uploader("Frame overlay PNG (with transparency)", type=["png"])
    frame_tol = st.slider("Frame match tolerance", 5, 60, 25,
                          help="Mean colour difference allowed where the frame should be.")
    st.divider()
    workers = st.slider("Parallel downloads", 1, 16, 8)

rules = {"min_px": min_px, "fill": fill, "white_thr": white_thr, "frame_tol": frame_tol}
frame_png = frame_file.getvalue() if frame_file else None

# ---------------- step 1: upload ----------------
st.header("1. Upload files")
c1, c2 = st.columns(2)
export_file = c1.file_uploader("Lazada export (.xlsx, sheet 'template')", type=["xlsx"])
media_file = c2.file_uploader("Media-data CSV (optional, SKU -> image URL)", type=["csv"])

if not export_file:
    st.info("Upload the Lazada export to start.")
    st.stop()

df = qc.load_export(export_file)
st.write(f"Loaded **{len(df):,}** products.")

# ---------------- step 2: choose columns ----------------
st.header("2. Choose what to check")
id_defaults = [c for c in ["Product ID", "Product Name", "status", "SellerSKU"] if c in df.columns]
id_cols = st.multiselect("Identifier columns to keep", df.columns.tolist(), default=id_defaults)

if media_file:
    media = pd.read_csv(media_file, dtype=str)
    m1, m2, m3 = st.columns(3)
    sku_df = m1.selectbox("SKU column in export", df.columns,
                          index=list(df.columns).index("SellerSKU") if "SellerSKU" in df.columns else 0)
    sku_m = m2.selectbox("SKU column in media CSV", media.columns)
    url_m = m3.selectbox("Image URL column in media CSV", media.columns,
                         index=min(1, len(media.columns) - 1))
    df = qc.attach_media(df, media, sku_df, sku_m, url_m)
    st.caption("Image URLs matched by SKU (first match wins, like VLOOKUP).")

img_cols_all = qc.image_columns(df) + (["Variation Image"] if "Variation Image" in df.columns else [])
img_cols = st.multiselect("Image columns to check", img_cols_all, default=img_cols_all[:1])

if "status" in df.columns:
    statuses = sorted(df["status"].dropna().unique())
    pick = st.multiselect("Only listings with status", statuses, default=[s for s in statuses if s == "active"] or statuses)
    df = df[df["status"].isin(pick)]

long = qc.to_long(df, img_cols, id_cols) if img_cols else pd.DataFrame()
st.write(f"**{len(long):,}** images ({long['Image URL'].nunique() if len(long) else 0:,} unique URLs) to check.")
limit = st.number_input("Limit (0 = all) - use a small number to test first", 0, 100000, 0)
if limit:
    long = long.head(limit)

# ---------------- step 3: run ----------------
st.header("3. Run checks")
if st.button("Run QC", type="primary", disabled=long.empty):
    bar = st.progress(0.0, text="Downloading and checking images...")
    res = qc.run_checks(long["Image URL"].tolist(), rules, frame_png, workers, lambda f: bar.progress(f))
    bar.empty()
    out = long.merge(res, on="Image URL", how="left")
    out["Manual QC"] = ""
    st.session_state["results"] = out

if "results" not in st.session_state:
    st.stop()

R = st.session_state["results"]
R["Final QC"] = R["Manual QC"].where(R["Manual QC"] != "", R["Auto QC"])

# ---------------- step 4: review ----------------
st.header("4. Review")
m = st.columns(4)
m[0].metric("Checked", len(R))
m[1].metric("Pass", int((R["Final QC"] == "PASS").sum()))
m[2].metric("Fail", int((R["Final QC"] == "FAIL").sum()))
m[3].metric("Error", int((R["Final QC"] == "ERROR").sum()))

f1, f2 = st.columns([1, 3])
view_f = f1.selectbox("Show", ["FAIL", "ERROR", "PASS", "All"])
reasons = sorted({r.strip() for s in R["Fail reasons"].fillna("") for r in s.split(",") if r.strip()})
reason_f = f2.multiselect("Fail reason contains", reasons)
V = R if view_f == "All" else R[R["Auto QC"] == view_f]
for r_ in reason_f:
    V = V[V["Fail reasons"].fillna("").str.contains(r_)]

tab_t, tab_g = st.tabs(["Table", "Gallery"])
with tab_t:
    page_size = 25
    pages = max(1, -(-len(V) // page_size))
    page = st.number_input("Page", 1, pages, 1)
    P = V.iloc[(page - 1) * page_size: page * page_size]
    show = ["Image URL"] + id_cols + ["Image Slot", "Width", "Height", "Fill %", "White bg %",
                                      "Auto QC", "Fail reasons", "Manual QC"]
    show = [c for c in dict.fromkeys(show) if c in P.columns]
    edited = st.data_editor(
        P[show], key=f"ed_{view_f}_{page}_{'|'.join(reason_f)}", hide_index=False,
        disabled=[c for c in show if c != "Manual QC"],
        column_config={
            "Image URL": st.column_config.ImageColumn("Preview", width="small"),
            "Manual QC": st.column_config.SelectboxColumn("Manual QC", options=["", "PASS", "FAIL"]),
        },
        row_height=90,
    )
    st.session_state["results"].loc[edited.index, "Manual QC"] = edited["Manual QC"]
    st.caption(f"{len(V):,} rows in this view. Set Manual QC to override the automatic result.")
with tab_g:
    G = V.head(40)
    cols = st.columns(5)
    for i, (_, r) in enumerate(G.iterrows()):
        with cols[i % 5]:
            st.image(r["Image URL"], use_container_width=True)
            st.caption(f"{r.get('SellerSKU', '')} | {r['Auto QC']}  \n{r.get('Fail reasons') or ''}")
    if len(V) > 40:
        st.caption(f"Showing first 40 of {len(V):,}. Use the filters above.")

# ---------------- step 5: export ----------------
st.header("5. Export")
R = st.session_state["results"]
R["Final QC"] = R["Manual QC"].where(R["Manual QC"] != "", R["Auto QC"])
buf = io.BytesIO()
with pd.ExcelWriter(buf, engine="openpyxl") as xw:
    R.to_excel(xw, sheet_name="QC Results", index=False)
    R.groupby("Final QC").size().rename("Images").reset_index().to_excel(xw, sheet_name="Summary", index=False)
d1, d2 = st.columns(2)
d1.download_button("Download Excel", buf.getvalue(), "image_qc_results.xlsx",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
d2.download_button("Download CSV", R.to_csv(index=False).encode("utf-8-sig"), "image_qc_results.csv", "text/csv")
