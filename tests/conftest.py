import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "src", "check_image"))
sys.path.insert(0, HERE)

# app.py tạo boto3 client lúc import; test thay chúng bằng bản giả, không gọi AWS.
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")
os.environ.setdefault("TABLE_NAME", "spqc-table")
