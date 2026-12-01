"""Embed filebox's command-line client into agent/avm.py as `avm box`.

    python3 deploy/vendor-filebox-client.py [path/to/filebox/client/filebox]     (run from the repo root)

Re-run after the client changes in the filebox repo, bump AVM_VERSION, and release as usual (docs/RELEASING.md).
tests/test_avm_box.py fails while the two copies differ on a machine that has both repos.
"""
import os
import re
import subprocess
import sys

SRC = os.path.abspath(os.path.expanduser(sys.argv[1] if len(sys.argv) > 1 else "~/Projects/filebox/client/filebox"))
REPO = os.path.dirname(os.path.dirname(SRC))
commit = subprocess.check_output(["git", "-C", REPO, "log", "-1", "--format=%h", "--", "client/filebox"],
                                 text=True).strip()
client = open(SRC).read()
assert "'''" not in client, "client source must not contain triple single quotes"
p = "agent/avm.py"
s = open(p).read()

BEGIN = "# >>> filebox client (vendored) >>>"
END = "# <<< filebox client (vendored) <<<"
block = (BEGIN + "\n"
         "# `avm box ...` is filebox's own command-line client (the filebox repo, client/filebox, commit %s),\n"
         "# embedded verbatim so every host with avm has it. Do not edit here: change it there and re-vendor.\n"
         "_FILEBOX_CLIENT = r'''%s'''\n"
         "\n\n"
         "def box_main(argv: List[str]) -> int:\n"
         "    \"\"\"avm box: the key comes from $FILEBOX_KEY, else AVM_FILEBOX_KEY in agent.conf (a per-host key); the address from\n"
         "    $FILEBOX_URL, else AVM_FILEBOX_URL, else the public one.\"\"\"\n"
         "    cfg = load_config(required=False) or {}\n"
         "    argv = list(argv)\n"
         "    dua_ok = \"--dua-ok\" in argv\n"
         "    argv = [a for a in argv if a != \"--dua-ok\"]\n"
         "    if argv and argv[0] in (\"put\", \"send\", \"remarkable\") and not dua_ok:\n"
         "        local = next((a for a in argv[1:] if not a.startswith(\"-\")), \"\")\n"
         "        off = cfg.get(\"AVM_TASK_LOG_OFF_DIRS\", \"\")\n"
         "        try:\n"
         "            here = os.getcwd()\n"
         "        except OSError:\n"
         "            here = \"\"\n"
         "        if off and ((here and _inside(here, off)) or (local and _inside(local, off))):\n"
         "            _say(\"avm box: refused. This directory or file is under a data-use agreement (AVM_TASK_LOG_OFF_DIRS), \"\n"
         "                 \"and filebox sends files through Cloudflare. Data covered by the agreement must not be uploaded. \"\n"
         "                 \"If this file holds none (results, figures, prose), repeat the command with --dua-ok.\\n\")\n"
         "            return 3\n"
         "    for env, conf in ((\"FILEBOX_KEY\", \"AVM_FILEBOX_KEY\"), (\"FILEBOX_URL\", \"AVM_FILEBOX_URL\")):\n"
         "        if not os.environ.get(env) and cfg.get(conf):\n"
         "            os.environ[env] = cfg[conf]\n"
         "    ns: Dict[str, Any] = {\"__name__\": \"avm_filebox\"}\n"
         "    exec(compile(_FILEBOX_CLIENT, \"<avm box>\", \"exec\"), ns)\n"
         "    return int(ns[\"main\"](argv, prog=\"avm box\"))\n"
         + END + "\n") % (commit, client)

if BEGIN in s:
    s = re.sub(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n", lambda m: block, s, flags=re.S)
else:
    anchor = "def main(argv: Optional[List[str]] = None) -> int:\n"
    assert s.count(anchor) == 1
    s = s.replace(anchor, block + "\n\n" + anchor)
    a = '''    argv = list(sys.argv[1:] if argv is None else argv)\n    command: List[str] = []\n'''
    assert s.count(a) == 1
    s = s.replace(a, '''    argv = list(sys.argv[1:] if argv is None else argv)\n    if argv and argv[0] == "box":   # filebox client: its own options, no hub needed\n        return box_main(argv[1:])\n    command: List[str] = []\n''')
    a = '''    p = sub.add_parser("queue", help="this host's resource queue: status / drain / resume")\n'''
    assert s.count(a) == 1
    s = s.replace(a, '''    sub.add_parser("box", help="filebox: send and fetch files through AVALON (see: avm box --help)")\n''' + a)
open(p, "w").write(s)
print("vendored client", commit, "into", p)
