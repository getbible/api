"""Snapshot the live service accounts, independent of NSS group enumeration order."""
import grp
import json
import os
import pwd
import sys


def account(name):
    user = pwd.getpwnam(name)
    # Restoration recreates managed groups alphabetically. Compare the complete
    # membership set while keeping the primary GID separate from that set.
    groups = sorted(set(os.getgrouplist(name, user.pw_gid)))
    return {"name": user.pw_name, "uid": user.pw_uid, "primary_gid": user.pw_gid,
            "groups": [(gid, grp.getgrgid(gid).gr_name) for gid in groups]}


if __name__ == "__main__":
    for username in sys.argv[1:]:
        print(json.dumps(account(username), sort_keys=True))
