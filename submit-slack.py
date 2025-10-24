#!/usr/bin/python3
#
# submit-slack.py - called on perforce trigger for submit. reports back what was changed to slack app.
#
# fp
# fall 2025
#

import sys
import subprocess
import os
from pathlib import Path

# sometimes, we don't have requests, and I don't have control over that server
try:
    import requests
    _have_requests = True
except Exception:
    _have_requests = False
    import json
    from urllib.request import Request, urlopen
    from urllib.error import URLError, HTTPError

webhook_url = os.environ.get("SLACK_WEBHOOK")
if not webhook_url:
    print("ERROR: SLACK_WEBHOOK environment variable is required", file=sys.stderr)
    sys.exit(1)

# Sensible defaults for the Perforce connection when run from a trigger where
# the environment may be sparse. These can still be overridden via env.
os.environ.setdefault("P4PORT", "ssl:your-perforce-server.example.com:1666")
os.environ.setdefault("P4USER", "p4status")
if not os.environ.get("P4_TICKET_FILE"):
    default_tix = "/p4/scripts/slackbot/p4status.tix"
    if os.path.exists(default_tix):
        os.environ["P4_TICKET_FILE"] = default_tix
if not os.environ.get("P4TRUST"):
    default_trust = "/p4/scripts/slackbot/p4trust"
    if os.path.exists(default_trust):
        os.environ["P4TRUST"] = default_trust

if len(sys.argv) < 3:
    print("Usage: submit-slack.py <change> <user>", file=sys.stderr)
    sys.exit(2)



def load_ticket():
    """Resolve a P4 ticket from env variables or the configured file."""
    ticket_path = os.getenv("P4_TICKET_FILE") or os.getenv("P4TICKETS")
    if ticket_path:
        try:
            ticket_text = Path(ticket_path).read_text(encoding="utf-8").strip()
        except OSError:
            ticket_text = ""
        if ticket_text:
            os.environ["P4_TICKET"] = ticket_text  # override any stale env
            return ticket_text
    # Fallback to env only if no ticket file available
    return (os.getenv("P4_TICKET") or os.getenv("P4TICKET") or "").strip()
os.environ["P4USER"] = "p4status"  # Force the service account for triggers to avoid inheriting wrong user.


# ---- Perforce helpers: respect P4PORT/P4USER and optional ticket

def p4_cmd(*args):
    cmd = ["p4"]
    p4port = os.getenv("P4PORT")
    p4user = os.getenv("P4USER")
    ptok = load_ticket()
    if p4port:
        cmd += ["-p", p4port]
    if p4user:
        cmd += ["-u", p4user]
    if ptok:
        cmd += ["-P", ptok]
    cmd += list(args)
    if os.getenv("SUBMIT_SLACK_DEBUG"):
        print("[submit-slack] running:", " ".join(cmd), file=sys.stderr)
    return cmd


# Optional: preflight (helps logs if ticket missing/expired but doesn't fail hard)
try:
    subprocess.run(p4_cmd("login", "-s"),
                   stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL,
                   check=False)
except Exception:
    pass
change = sys.argv[1]
user = sys.argv[2]


def get_description_from_describe(change):
    try:
        # Use authenticated p4 invocation and suppress diffs for speed/size
        out = subprocess.run(p4_cmd("-ztag", "describe", "-s", change), capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError:
        return None
    lines = []
    if os.getenv("SUBMIT_SLACK_DEBUG"):
        print("[submit-slack] describe stdout (head):\n" + "\n".join(out.stdout.splitlines()[:20]), file=sys.stderr)
    for line in out.stdout.splitlines():
        # p4 -ztag describe emits description as tagged 'desc' entry. Some
        # versions include a space after desc, others may not; be lenient.
        if line.startswith("... desc"):
            parts = line.split(" ", 2)
            if len(parts) >= 3:
                lines.append(parts[2])
            else:
                lines.append("")
    return "\n".join(lines).strip() if lines else None


def get_description_from_change_spec(change):
    try:
        # Non-tagged spec output so we can parse the Description: block
        out = subprocess.run(p4_cmd("change", "-o", change), capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError:
        return None
    lines = out.stdout.splitlines()
    desc_lines = []
    in_desc = False
    for l in lines:
        # In 'p4 change -o' the Description: field is followed by indented lines
        if in_desc:
            if l.startswith('\t') or l.startswith('    '):
                desc_lines.append(l.lstrip('\t').lstrip())
            else:
                break
        if l.startswith('Description:'):
            in_desc = True
    return "\n".join(desc_lines).strip() if desc_lines else None


def get_files_from_describe(change, limit=25):
    """Return a list of formatted file entries from p4 describe -s.

    Each entry looks like: '• `action //depot/path#rev`'
    """
    try:
        out = subprocess.run(
            p4_cmd("-ztag", "describe", "-s", change),
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        return []
    files_by_idx = {}
    for line in out.stdout.splitlines():
        if not line.startswith("... "):
            continue
        parts = line[4:].split(" ", 1)
        if len(parts) < 2:
            continue
        key, value = parts[0], parts[1]
        if key.startswith("depotFile"):
            idx = key[len("depotFile"):]
            files_by_idx.setdefault(idx, {})["depotFile"] = value
        elif key.startswith("action"):
            idx = key[len("action"):]
            files_by_idx.setdefault(idx, {})["action"] = value
        elif key.startswith("rev"):
            idx = key[len("rev"):]
            files_by_idx.setdefault(idx, {})["rev"] = value
    # Sort by numeric index if possible
    def idx_key(k):
        try:
            return int(k)
        except ValueError:
            return 10**9
    entries = []
    for idx in sorted(files_by_idx.keys(), key=idx_key)[:limit]:
        row = files_by_idx[idx]
        depot = row.get("depotFile", "")
        action = row.get("action", "edit")
        rev = row.get("rev")
        loc = f"{depot}#{rev}" if depot and rev else depot
        if not loc:
            continue
        entries.append(f"• `{action} {loc}`")
    return entries


commit_message = get_description_from_describe(change)
if not commit_message:
    commit_message = get_description_from_change_spec(change)
if not commit_message:
    commit_message = "_No commit message provided_"

files_changed = get_files_from_describe(change, limit=25)

message_parts = [
    f"User *{user}* submitted changelist `{change}`:",
    f"*Commit message:*\n{commit_message}",
]
if files_changed:
    message_parts.append("")
    message_parts.append("*Files:*")
    message_parts.extend(files_changed)
    if len(files_changed) == 25:
        message_parts.append("_(truncated)_")

message = "\n".join(message_parts) + "\n"


def post_to_slack(payload_text):
    if not webhook_url:
        print("ERROR: webhook_url is not set", file=sys.stderr)
        return False
    if os.getenv("SUBMIT_SLACK_DEBUG"):
        print("[submit-slack] debug payload:\n" + payload_text, file=sys.stderr)
        return True
    
    if _have_requests:
        try:
            requests.post(webhook_url, json={"text": payload_text}, timeout=8)
            return True
        except Exception as e:
            print(f"Failed to post to Slack (requests): {e}", file=sys.stderr)
            return False
    else:
        data = json.dumps({"text": payload_text}).encode("utf-8")
        req = Request(webhook_url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=5) as resp:
                resp.read()
            return True
        except (HTTPError, URLError) as e:
            print(f"Failed to post to Slack (urllib): {e}", file=sys.stderr)
            return False


post_to_slack(message)
