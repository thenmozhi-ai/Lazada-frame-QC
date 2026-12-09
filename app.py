import runpy
from pathlib import Path

import streamlit as st

st.set_page_config(page_title="Marketplace QC", layout="wide")
HERE = Path(__file__).parent

mode = st.sidebar.radio("Mode", ["Marketplace Image QC", "Frame Validation"], key="mode")
st.sidebar.divider()

if mode == "Frame Validation":
    from frame_validation import render
    render()
else:
    runpy.run_path(str(HERE / "image_qc.py"), run_name="image_qc")
