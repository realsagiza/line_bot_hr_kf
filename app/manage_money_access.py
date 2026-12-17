"""
Manage who may use the cash pages. Takes effect at once, no restart needed.

  docker exec line-bot-flask python app/manage_money_access.py list
  docker exec line-bot-flask python app/manage_money_access.py add U... "name" [--approver]
  docker exec line-bot-flask python app/manage_money_access.py remove U...
"""
import argparse
import json
import os
import re

from money_auth import INSTANCE_DIR

PATH = os.path.join(INSTANCE_DIR, "access.json")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    add = sub.add_parser("add")
    add.add_argument("user_id")
    add.add_argument("name")
    add.add_argument("--approver", action="store_true")
    sub.add_parser("remove").add_argument("user_id")
    a = ap.parse_args()

    data = {"staff": {}, "approvers": {}}
    if os.path.exists(PATH):
        with open(PATH, encoding="utf-8") as f:
            data = json.load(f)  # stop on a broken file rather than overwrite it

    if a.cmd != "list":
        if not re.fullmatch(r"U[0-9a-f]{32}", a.user_id):
            ap.error("user_id must look like U followed by 32 hex characters")
        for group in data.values():
            group.pop(a.user_id, None)
        if a.cmd == "add":
            data["approvers" if a.approver else "staff"][a.user_id] = a.name
        os.makedirs(INSTANCE_DIR, mode=0o700, exist_ok=True)
        tmp = PATH + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, PATH)

    for group in ("approvers", "staff"):
        print(f"[{group}]")
        for uid, name in data[group].items():
            print(f"  {uid}  {name}")


if __name__ == "__main__":
    main()
