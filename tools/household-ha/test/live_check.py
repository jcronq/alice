"""Goes through everything household-ha can do, in the throwaway Home Assistant of real-ha.sh.

Runs as the assistant's user: bash real-ha.sh check. Prints what she would see; stops at the first surprise.
"""
import json
import re
import subprocess
import sys

STAGING = "/opt/household/staging/ha-config"
ASKED = "Kim, today: 'please'"


def run(*args, rc=0, has=(), hasnt=()):
    print("\n$ household-ha " + " ".join(args), flush=True)
    r = subprocess.run(["sudo", "-n", "household-ha", *args], capture_output=True, text=True)
    out = r.stdout + r.stderr
    print(out.rstrip())
    for text in [has] if isinstance(has, str) else has:
        assert text in out, f"missing: {text}"
    for text in [hasnt] if isinstance(hasnt, str) else hasnt:
        assert text not in out, f"should not be there: {text}"
    assert r.returncode == rc, f"exit code {r.returncode}, not {rc}"
    return out


def do(*args, rc=0, has=(), asked=ASKED):
    """First the dry run, then the same with its code."""
    code = re.search(r"--apply (\w+)", run(*args))[1]
    return run(*args, "--apply", code, "--asked", asked, rc=rc, has=has)


def write(name, text):
    with open(f"{STAGING}/{name}.yaml", "w") as f:
        f.write(text)


def flow_of(text):
    return re.search(r"(?:answer|form) (\w{6})", text)[1]


def section(name):
    print(f"\n{'=' * 20} {name}", flush=True)


section("overview: the automatic page")
run("overview", "show", has="is automatic")
write("temp", "type: tile\nentity: sensor.outside_temperature\n")
run("overview", "add", "--card", "temp", "--to", "1.1", rc=2, has="automatic page")
run("overview", "take-control", has=["--stop-automatic-updates", "Left out", "Nothing has been changed"])
do("overview", "take-control", "--stop-automatic-updates", has="opens first now")
before = run("overview", "show", has="our-overview")

section("overview: cards and views")
do("overview", "add", "--card", "temp", "--to", "1.1", "--at", "2", has="read the page back")
assert "1.1.2  tile: Outside Temperature" in run("overview", "show")
run("overview", "show", "1.1.2", has="entity: sensor.outside_temperature")
write("temp", "type: tile\nentity: sensor.outside_temperature\nname: Garden\n")
do("overview", "change", "1.1.2", "--card", "temp", has="read the page back")
write("page", "title: Garden\nicon: mdi:flower\n")
do("overview", "add", "--view", "page", has="read the page back")
do("overview", "move", "1.1.2", "--to", "2.new", has="read the page back")
do("overview", "move", "2", "--at", "1", has="read the page back")
write("page", "title: Outside\n")
do("overview", "change", "1", "--view", "page", has="read the page back")
assert "1.1.1  tile \"Garden\"" in run("overview", "show")
do("overview", "remove", "1.1.1", has="read the page back")

section("overview: what is refused")
write("typo", "type: tile\nentity: sensor.outside_temperatur\n")
run("overview", "add", "--card", "typo", "--to", "1.1", rc=2, has="Perhaps: sensor.outside_temperature")
write("door", "type: tile\nentity: lock.front_door\n")
out = run("overview", "add", "--card", "door", "--to", "1.1", has="--security-ok")
code = re.search(r"--apply (\w+)", out)[1]
run("overview", "add", "--card", "door", "--to", "1.1", "--apply", code, "--asked", ASKED, rc=2, has="--security-ok")
out = run("overview", "add", "--card", "temp", "--to", "1.1")
code = re.search(r"--apply (\w+)", out)[1]
run("overview", "add", "--card", "temp", "--to", "1.1", "--apply", code, rc=2, has="--asked")
run("overview", "add", "--card", "temp", "--to", "1.1", "--apply", code, "--asked", "Somebody, today: please", rc=2, has="Kim, Robin")
run("overview", "add", "--card", "temp", "--to", "1.1", "--apply", "00000000", "--asked", ASKED, rc=2, has="doesn't fit")
run("overview", "show", "9.9", rc=2, has="there is no")

section("overview: all the way back")
for _ in range(8):
    do("overview", "undo", has="as it was before")
run("overview", "undo", rc=2, has="no change of mine")
run("overview", "show", has="is automatic")

section("overview: other kinds of pages")
run("overview", "add", "--card", "temp", "--to", "1", "--dashboard", "file-page", rc=2, has="written by its owner in a file")
run("overview", "remove", "1", "--dashboard", "map", rc=2, has="automatic page")
do("overview", "take-control", "--stop-automatic-updates", "--dashboard", "map", has="page of their own now")
run("overview", "show", "--dashboard", "map", has="1.1.1  heading")
do("overview", "undo", has="as it was before")
run("overview", "show", "--dashboard", "map", has="is automatic")

section("integrations: one with an address, and back")
run("integrations", "add", "pingg", rc=2, has="Perhaps: ")
flow = flow_of(do("integrations", "add", "ping"))
out = do("integrations", "answer", flow, "host=127.0.0.1", has="works")
assert "127.0.0.1 (ping): works" in run("integrations", "list")
flow = flow_of(do("integrations", "options", "127.0.0.1"))
out = run("integrations", "answer", flow, "consider_home=60")
do("integrations", "answer", flow, "consider_home=60", has="works")
do("integrations", "undo", has="has its old settings again")
do("integrations", "reload", "127.0.0.1", has="works again")
do("integrations", "undo", has="is switched off")
run("integrations", "list", has="switched off")

section("integrations: a menu, choices, more than one page")
flow = flow_of(do("integrations", "add", "group"))
run("integrations", "answer", flow, "--choose", "nonsense", rc=2, has="--choose one of")
do("integrations", "answer", flow, "--choose", "light")
run("integrations", "answer", flow, "nme=x", rc=2, has="this form has no nme")
do("integrations", "answer", flow, "name=Both lamps", "entities=light.bed_light,light.ceiling_lights", has="works")
flow = flow_of(do("integrations", "options", "Both lamps"))
run("integrations", "abort", flow, has="Nothing was changed")
flow = flow_of(do("integrations", "options", "Kitchen Sink", "--security-ok"))
do("integrations", "answer", flow, "section_1.bool=yes", "section_1.int=25", "--security-ok", has="works")
do("integrations", "undo", "--security-ok", has="old settings")
flow = flow_of(do("integrations", "add", "group"))
do("integrations", "answer", flow, "--choose", "lock", "--security-ok")
run("integrations", "answer", flow, "name=Doors", "entities=lock.front_door", has="--security-ok")
run("integrations", "abort", flow)

section("integrations: logins stay with people")
run("integrations", "add", "nut")
flow = flow_of(do("integrations", "add", "unifiprotect", "--security-ok"))
do("integrations", "answer", flow, "--choose", "full", "--security-ok",
   has=["Missing:", "themselves in Home Assistant", "stopped here"])
out = do("integrations", "add", "mqtt")
if "answer" in out:
    flow = flow_of(out)
    run("integrations", "answer", flow, "broker=10.0.0.9", "password=hunter2-made-up", rc=2, has="never in here",
        hasnt="hunter2")
    run("integrations", "answer", flow, "broker=10.0.0.9", has="left empty")
    do("integrations", "answer", flow, "broker=127.0.0.1", rc=0, has="Home Assistant says")
    run("integrations", "abort", flow, has="Nothing was changed")
hidden = ("made-up-password-1", "made-up-pin-2")
flow = flow_of(do("integrations", "options", "Made-up box"))
run("integrations", "form", flow, has=["a secret, is set, stays as it is", "now: 10.0.0.5"], hasnt=hidden)
run("integrations", "answer", flow, "access=other", rc=2, has="never in here")
run("integrations", "answer", flow, "host=http://me:made-up-3@10.0.0.6", rc=2, has="never in here", hasnt="made-up-3")
run("integrations", "answer", flow, "host=10.0.0.6", "room=", has=["stays as it is (not shown)", "Attic"], hasnt=hidden)
do("integrations", "answer", flow, "host=10.0.0.6", "room=", has="works")
do("integrations", "undo", has="compared with the copy from before")     # so the password is the same, too
waiting = re.search(r"(\w{6}) kitchen_sink", run("integrations", "list"))[1]
flow = flow_of(do("integrations", "continue", waiting, "--security-ok"))
do("integrations", "answer", flow, "--security-ok", has="works")
run("integrations", "add", "ping", "--apply", "1", "--asked", "Kim, today: the password is hunter2", rc=2, hasnt="hunter2")

section("repairs")
run("repairs", "list", has=["blinker fluid", "There is no repair to start"])
run("repairs", "show", "kitchen_sink/transmogrifier_deprecated", has="More: https://")
run("repairs", "fix", "kitchen_sink/unfixable_problem", rc=2, has="no repair for")
flow = flow_of(do("repairs", "fix", "kitchen_sink/out_of_blinker_fluid", "--security-ok", has="Blinker fluid needs to be refilled"))
do("repairs", "answer", flow, "--security-ok", has="gone from the list")
run("repairs", "list", hasnt="blinker")
do("repairs", "fix", "kitchen_sink/cold_tea", "--security-ok", rc=2, has="Cannot reheat the tea")
run("repairs", "undo", rc=2, has="can't be taken back")
print("\n" + json.dumps({"all": "as expected"}))
sys.exit(0)
