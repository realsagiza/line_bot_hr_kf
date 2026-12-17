"""
Manage who may use the cash pages. Takes effect at once, no restart needed.

  docker exec line-bot-flask python app/manage_money_access.py list
  docker exec line-bot-flask python app/manage_money_access.py add U... "name" [--approver | --owner]
  docker exec line-bot-flask python app/manage_money_access.py role U... staff|approver|owner
  docker exec line-bot-flask python app/manage_money_access.py remove U...
  docker exec line-bot-flask python app/manage_money_access.py history

An owner can approve payouts and also opens the "จัดการสิทธิ์" page. Only this command can appoint one.
Every change is recorded in the history; --by "name" before the command says who made it.
"""
import argparse
import sys

import access_store


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--by", default="คำสั่งบนเซิร์ฟเวอร์")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("history")
    add = sub.add_parser("add")
    add.add_argument("user_id")
    add.add_argument("name")
    level = add.add_mutually_exclusive_group()
    level.add_argument("--approver", action="store_true")
    level.add_argument("--owner", action="store_true")
    role = sub.add_parser("role")
    role.add_argument("user_id")
    role.add_argument("role", choices=list(access_store.GROUPS))
    sub.add_parser("remove").add_argument("user_id")
    a = ap.parse_args()

    try:
        if a.cmd == "history":
            for e in reversed(access_store.read_history()):
                print(f"{e.get('at')}  {e.get('by_name')}: {e.get('action')}  {e.get('user_id')}  "
                      f"{e.get('name')}  {e.get('from') or '-'} -> {e.get('to') or '-'}")
            return
        if a.cmd == "add":
            new_role = "owner" if a.owner else "approver" if a.approver else "staff"
            access_store.change_role(a.user_id, new_role, name=a.name, by_name=a.by, create=True)
        elif a.cmd == "role":
            access_store.change_role(a.user_id, a.role, by_name=a.by)
        elif a.cmd == "remove":
            access_store.change_role(a.user_id, None, by_name=a.by)
        access = access_store.read_access()
    except (access_store.AccessError, access_store.ChangeRefused) as e:
        sys.exit(f"error: {e}")

    for group, people in access.items():
        print(f"[{group}]")
        for uid, name in people.items():
            print(f"  {uid}  {name}")


if __name__ == "__main__":
    main()
