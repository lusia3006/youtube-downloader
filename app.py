"""YouTube / SOOP VOD 다운로더 (구간 자르기 지원)

실행:  python app.py   ->  http://localhost:5000
필요:  pip install -r requirements.txt  /  ffmpeg 설치 (PATH에 있어야 함)
"""
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.utils import download_range_func
from flask import Flask, abort, jsonify, render_template_string, request, send_file
import os
import subprocess

print("DENO EXISTS:", os.path.exists("/opt/render/.deno/bin/deno"))

try:
    print("DENO VERSION:", subprocess.check_output(
        ["/opt/render/.deno/bin/deno", "--version"],
        text=True
    ))
except Exception as e:
    print("DENO ERROR:", e)
app = Flask(__name__)

DOWNLOAD_DIR = Path(__file__).parent / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

# 허용 도메인 (아무 URL이나 서버가 열지 않도록 제한)
ALLOWED_HOSTS = (
    "youtube.com", "youtu.be",
    "sooplive.co.kr", "sooplive.com", "afreecatv.com
