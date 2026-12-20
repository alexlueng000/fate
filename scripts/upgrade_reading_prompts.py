"""Preview changes by default. The seven product seeds must already exist."""
import argparse
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import SessionLocal
from app.services.reading_prompts import upgrade


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", metavar="DATABASE", help="确认写入当前配置所指的数据库名")
    args = parser.parse_args()
    with SessionLocal() as db, db.begin():
        name = db.get_bind().url.database
        print("数据库", name)
        if args.apply and args.apply != name:
            parser.error("数据库名不匹配")
        result = upgrade(db, bool(args.apply))
        for code, status in result.items():
            print(code, status)
        if any(status.startswith("缺少") for status in result.values()):
            raise SystemExit("请先核对商品初始化配置，本次未写入")


if __name__ == "__main__":
    main()
