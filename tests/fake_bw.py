"""Stand-in for the Bitwarden CLI used by the tests. Behaviour comes from scenario.json next to
this file's copy; every invocation is appended to calls.jsonl (no secret values recorded)."""

import base64
import json
import os
import sys
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
scenario = json.load(open(os.path.join(HERE, "scenario.json")))
args = [a for a in sys.argv[1:] if a != "--nointeraction"]
app = os.environ.get("BITWARDENCLI_APPDATA_DIR", "")
data_file = os.path.join(app, "data.json")
call = {
    "args": args,
    "nointeraction": "--nointeraction" in sys.argv,
    "env_keys": sorted(k for k in os.environ if k.startswith("BW")),
    "appdata": app,
}


def log(**extra):
    with open(os.path.join(HERE, "calls.jsonl"), "a") as f:
        f.write(json.dumps(call | extra) + "\n")


def fail(msg):
    log(failed=True)
    print(msg, file=sys.stderr)
    sys.exit(1)


if args[:1] in (["status"], ["config"]):
    if not os.path.exists(data_file):
        json.dump(
            {"stateVersion": 99, "global_applicationId_appId": str(uuid.uuid4())},
            open(data_file, "w"),
        )
    log()
    print('{"status":"unauthenticated"}' if args[0] == "status" else "Saved setting `config`.")
elif args[:2] == ["login", "--apikey"]:
    call["app_id"] = json.load(open(data_file))["global_applicationId_appId"]
    if scenario.get("login_error"):
        fail(scenario["login_error"].replace("{secret}", os.environ["BW_CLIENTSECRET"]))
    open(os.path.join(app, "who"), "w").write(os.environ["BW_CLIENTID"])
    log()
    print("You are logged in!")
elif args[:1] == ["unlock"]:
    if os.environ.get("BW_PASSWORD") != scenario.get("password", "right-pass"):
        fail("Invalid master password.")
    log()
    print("sess-" + open(os.path.join(app, "who")).read(), end="")
elif args[:2] == ["send", "create"]:
    body = json.loads(base64.b64decode(sys.stdin.read()))
    call["body"] = body
    if scenario.get("send_error"):
        fail(scenario["send_error"])
    who = os.environ["BW_SESSION"].removeprefix("sess-")
    log()
    print(
        json.dumps(
            {
                "object": "send",
                "id": f"id-{who}",
                "accessId": f"acc-{who}",
                "accessUrl": f"https://send.bitwarden.com/#acc-{who}/k3y",
                "expirationDate": body["expirationDate"],
                "deletionDate": body["deletionDate"],
                "maxAccessCount": body["maxAccessCount"],
                "name": body["name"],
            }
        )
    )
else:
    fail(f"unknown command {args}")
