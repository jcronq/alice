"""Invented messages for ``test_secret_net``: 220 ordinary ones and 80 that give a secret away.

Written by somebody who didn't know the rules of the net. No real people, numbers or
credentials. Keys are put together here from random pieces, so that no scanner takes
this file for a leak."""
import base64
import json
import random
import string
import uuid

R = random.Random(90417)
AN = string.ascii_letters + string.digits
HX = "0123456789abcdef"
B64 = AN + "+/"
URL = AN + "-_"


def r(chars, n):
    return "".join(R.choice(chars) for _ in range(n))


def hx(n):
    return r(HX, n)


def uid():
    return str(uuid.UUID(int=R.getrandbits(128), version=4))


def digits(n):
    return str(R.randint(1, 9)) + r(string.digits, n - 1)


# ------------------------------------------------------------------ ordinary
HARD = [
    # talk about passwords, pins, keys, without giving one
    "the password is wrong again",
    "whats the wifi password",
    "Password is still not working on the tv, tried it 3 times",
    "my password is too long to type with the remote lol",
    "the pin is on the back of the box i think",
    "did you change the router password or was that me",
    "i forgot my password AGAIN",
    "the wifi password is the same as before",
    "password is case sensitive right?",
    "can you make me reset my bank password every 90 days, like remind me",
    "The password is written on the sticky note on the fridge",
    "is it bad that i use the same password for everything 😬",
    "passwords must be at least 12 characters, one uppercase, one number and one symbol. who comes up with this",
    "password: required\nemail: required\nphone: optional\n\nthats what the form says, why is it not submitting",
    "don't ever send my password in the group chat please",
    "Your password expires in 14 days. <- is this email legit or phishing",
    "the new password is shorter, finally",
    "pw reset link never showed up, checked spam too",
    "what does \"incorrect PIN, 2 attempts remaining\" mean will it eat my card",
    "secret: i already bought her birthday present 🤫",
    "The secret is a pinch of nutmeg",
    "the secret ingredient is anchovies dont tell the kids",
    "key takeaway: we need a bigger freezer",
    "the key is under the mat",
    "The key is to let the dough rest overnight",
    "spare key is with the neighbours, second hook",
    "what key is this song in? sounds like F# minor to me",
    "Key: Bb major, 6/8, tempo 92. can you find a backing track",
    "transpose it from C#m to Em pls the high notes are killing me",
    "should the boss drop the silver key or the bone key? silver key opens the crypt, bone key does nothing yet",
    "add a skeleton key to the game that breaks after 3 uses",
    "the passcode puzzle in room 4 is too easy, everyone guesses it from the painting",
    "token economy idea: arena tokens drop at 5% and you trade 40 tokens for the cloak",
    "that run used 184,223 input tokens and 9,410 output tokens, why so many",
    "max_tokens: 8192 is too low for the summaries, bump it to 16384",
    "tokens per second went from 41.7 to 28.3 after the update",
    "is 200000 tokens of context enough for the whole rulebook",
    "how do i make a new github token? the old one ran out",
    "token expired again. third time this month",
    "I rotated the api key yesterday so if something breaks thats why",
    "where do you keep the api keys? not asking for them just where",
    "do we need an API key for the weather thing or is it free",
    "New policy at work: no passwords in email, no shared logins, MFA on everything, badge pin changes every quarter. kill me",
    "whats a good password manager for my mum, she's 71 and has a notebook",
    "bitwarden or 1password? which one would you pick",
    "2fa codes arrive like 5 minutes late, is it my phone",
    "never type your pin if someone is standing right behind you, told the kids today",
    "the alarm code is only for the side door isnt it",
    "Change the pin for the garage keypad please, call me when youre ready and ill tell you which",
    "pin 4 on the connector is ground, pin 1 is 12v",
    "GPIO pin 17 for the relay, pin 27 for the button",
    "pinned the message about saturday so nobody forgets",
    "password protected pdf from the school, cant open it",
    "username is fine its the password it doesn't like",
    "login: failed\nauth: failed\npatience: failed",
    "Bearer of bad news: the cake collapsed",
    "whats the difference between a public key and a private key, explain like im 10",
    "my ssh key isnt being accepted on the new box, permission denied (publickey)",
    "the secret garden or secret life of bees for book club?",
    "is The Password Game still online, that was hilarious",
    "Can we watch The Key to Midnight Harbor tonight? think its on the server",
    "add these to the library: The Token Thief, Private Key, A Secret Kept, Pin Drop",
    "movie night poll\n1. Swordfish\n2. Sneakers\n3. WarGames\n4. The Conversation",
    # links
    "https://shop.example.com/p/hiking-boots?color=dk-brown&size=44&utm_source=newsletter&utm_medium=email&utm_campaign=winter_sale_2026&gclid=" + r(URL, 58),
    "look at this one https://homes.example.org/listing/48213377?view=gallery&ref=share_sheet&sid=" + uid() + " the kitchen!!",
    "https://video.example.com/watch?v=" + r(URL, 11) + "&list=PL" + r(URL, 32) + "&index=7",
    "can you check the price here? https://www.example-travel.com/search?from=OSL&to=LIS&depart=2027-04-02&return=2027-04-11&adults=2&children=1&cabin=economy&sort=price_asc&session=results",
    "directions: https://maps.example.com/dir/?api=1&origin=44.0512,-71.1284&destination=44.2706,-71.3033&travelmode=driving",
    "https://docs.example.dev/auth/api-keys#rotating-a-key says you can have two at once",
    "https://news.example.com/2026/12/why-passwords-refuse-to-die-and-what-comes-next good read",
    # ids and hashes
    "revert " + hx(40) + " please, it broke the map",
    "its fixed in " + hx(7) + " i think, or maybe " + hx(7),
    "sha256 of the iso should be " + hx(64) + " can you check",
    "SHA256 (backup-2026-12-20.tar.zst) = " + hx(64),
    "md5 doesnt match, i get " + hx(32),
    "the device id is " + uid() + ", its the lamp in the hall",
    "job " + uid() + " has been stuck at 99% since lunch",
    "docker image is sha256:" + hx(64) + " on both machines so its not that",
    "\"integrity\": \"sha512-" + r(B64, 86) + "==\" keeps changing in the lockfile, why",
    "commit " + hx(40) + "\nAuthor: buildbot\nDate:   Mon Dec 14 09:12:44 2026\n\n    tidy up quest loader\n\nwhat did this actually change",
    "order number 114-" + digits(7) + "-" + digits(7) + " never arrived",
    "tracking 1Z" + r(string.ascii_uppercase + string.digits, 16) + " says delivered but theres nothing on the porch",
    "Your parcel " + digits(22) + " is out for delivery\n\n^ can you tell me when its close",
    "booking ref QX7LMP, flight at 06:40, terminal 2",
    "serial number on the washer: WM-" + digits(4) + "-" + r(string.ascii_uppercase, 3) + digits(8) + " is it still under warranty?",
    "S/N " + r(string.ascii_uppercase + string.digits, 12) + " model HX-450B, need the manual",
    "the vin is 1ZZFAKE00XX" + digits(6) + " what oil does it take",
    "isbn 978-0-00-000000-2 is that the hardcover or paperback",
    "plumber is 555-0142, dentist is (555) 010-0177. save those",
    "call +1 555 010 0199 and ask if they have the part",
    "invoice INV-2026-004817 for 1,284.50 due 15/01, remind me on the 12th",
    "mac address of the new plug is 02:00:5e:10:a4:7c, call it 'aquarium pump'",
    "it gave me ipv6 2001:db8:85a3::8a2e:370:7334 and no ipv4 at all",
    # files, models, code, config
    "put it in ~/projects/dungeon/assets/keys/golden_key_v3.png",
    "/etc/ssh/sshd_config line 57: PasswordAuthentication no",
    "delete /srv/media/tv/Harbour.Lights.S02E07.1080p.WEB-DL.DDP5.1.H.264-NOGRP.mkv its corrupted",
    "try Qwen3-30B-A3B-Instruct-Q8_0.gguf instead of the q4 one",
    "is claude-opus-4-1-20250805 or gpt-4o-mini-2024-07-18 cheaper for this",
    "password = os.environ[\"DB_PASSWORD\"]  <- it says KeyError here",
    "API_KEY=your-api-key-here\nthats literally whats in the readme, what do i put",
    "export GITHUB_TOKEN=$(gh auth token) does this stay after reboot?",
    "the compose file has POSTGRES_PASSWORD: ${POSTGRES_PASSWORD} but its empty when it starts",
    "def check_password(user, password):\n    return hash(password) == user.password_hash\n\nis this ok or terrible",
    "if (token == null) { return res.status(401).json({ error: 'missing token' }); }\nwhy do i always end up in here",
    "secrets:\n  api_key: !secret weather_api_key\n\nwhere does that file live",
    "curl -H \"Authorization: Bearer $TOKEN\" https://api.example.com/v1/lights gives me 403",
    "password: ********\nthats all it shows me, no eye icon",
    "github keys start with ghp_ and the anthropic ones with sk-ant- right?",
    "<input type=\"password\" name=\"password\" placeholder=\"Password\"> why does autofill skip this",
    "{\"password\": null, \"token\": \"\", \"expires_in\": 3600} is the response normal",
    "error: Invalid API key provided. You can find your API key in your account settings.",
    "FATAL: password authentication failed for user \"gamedb\"",
    "Error 0x80070005: Access is denied. windows is so helpful",
    "TypeError: Cannot read properties of undefined (reading 'accessToken')\n    at refresh (/app/dist/session.js:118:24)",
    "ERR_SSL_VERSION_OR_CIPHER_MISMATCH on the tablet only",
    "remote: Support for password authentication was removed. what does it want then",
    "git checkout -b fix/token-refresh-race && git push -u origin fix/token-refresh-race",
    "sort by key: sorted(d.items(), key=lambda kv: kv[1], reverse=True)",
    "UPDATE users SET password_reset_at = NOW() WHERE id = 42; safe to run?",
    "firmware 3.14.2-rc1+build.20261203 is out, worth it?",
    "node v22.11.0, npm 10.9.0, python 3.12.8. anything too old?",
]

EASY = [
    "ok", "👍", "thx!!", "morning", "what time is it in tokyo rn",
    "turn off the kitchen lights", "lights off everywhere except the hallway pls",
    "make the living room warmer", "set thermostat to 20.5 until 10pm then 17",
    "is the garage door open", "did i leave the oven on",
    "it's freezing in the bedroom!!! why", "dim the hall to 15% after 11 every night",
    "play something calm", "volume down a bit its too loud for the baby",
    "is the new season of that lighthouse show on the server yet",
    "movie buffers every 2 min, can you look",
    "can u download subtitles in norwegian for the one we watched yesterday",
    "restart plex it's being weird",
    "had 2 eggs, toast w butter, coffee",
    "lunch was leftover lasagna about 350 g",
    "dinner: salmon, rice, broccoli. maybe 650 kcal?",
    "milk\neggs\nbread\ncat litter\nthose crackers i like",
    "add oat milk and 2 lemons to the list",
    "take bananas off the list we have like nine",
    "Pancakes: 3 dl flour, 6 dl milk, 3 eggs, 1/2 tsp salt, 2 tbsp melted butter. Rest 20 min. Save this",
    "how long do i boil a goose egg",
    "bread recipe: 500g flour, 350g water, 10g salt, 3g yeast, 18h room temp, bake 250C 30 min lid on 15 off",
    "whats 3/4 cup in ml",
    "the shelf is 82.5 x 28 x 190 cm will it fit next to the door, gap is 84",
    "remind me to call grandma at 6", "remind me tmrw 8am bins", "cancel the reminder about the bins",
    "whens the next dentist appt", "am i free thursday evening",
    "move the vet from 3 jan to 5 jan if they have anything after 4pm",
    "whats the weather gonna be like for the hike saturday",
    "do i need an umbrella", "running late 20 min, tell them if they ask",
    "Can you write a nice message to the neighbour thanking them for shovelling our drive? Not too formal, she's lovely but a bit shy.",
    "no thats not what i meant. i meant the other lamp, the tall one by the window",
    "why did you do that", "haha that was actually funny", "good night alice 💤",
    "bench 80 x 8, 8, 7\nrow 70 x 10, 10, 10\ncurls 14 x 12, 12\ndone",
    "ran 5.2 km in 31:14, knee ok", "weighed in at 78.4 this morning",
    "slept terrible, maybe 4 hrs", "how much protein is in skyr",
    "the goblin merchant talks way too much, cut his lines in half",
    "players keep getting stuck behind the waterfall, add a ladder or something",
    "New zone idea: a drowned library where the books whisper if you stand still. No fights at all, just listening. Reward is a map with one corner missing.",
    "rat king has 400 hp and thats insane for level 3",
    "can the fog in the swamp move slower",
    "found a typo in the inn: 'the fire crackels'", "is anyone online in the game right now",
    "how many open PRs do i have", "close issue 212 its a duplicate of 198",
    "why is CI red on main", "write a changelog for this weeks commits, short",
    "rebase the inventory branch when you get a sec",
    "whats the difference between merge and rebase again",
    "deploy it", "rollback!!", "server fan is super loud is it hot in there",
    "how much disk space is left on the nas", "internet is down upstairs but fine downstairs",
    "the printer is offline again. of course it is", "ping me when the backup is done",
    "book rec for a 9 yr old who loves sharks?",
    "how does the lighthouse one end, dont care about spoilers",
    "translate 'we'll be there around noon' to spanish",
    "how do you spell accomodate", "whats the capital of burkina faso",
    "why is the sky orange", "how many days til easter", "split 1840 by 3 with 15% tip on top",
    "convert 250 usd to nok",
    "Bday party plan:\n- 14:00 guests\n- 14:30 cake 🎂\n- 15:00 treasure hunt\n- 16:30 everyone goes home (please)",
    "he took his first steps today!!!! 😭😭❤️",
    "kid has a fever 38.7, when should i worry",
    "ordered pizza, should be here 18:45", "whos at the door",
    "the camera in the driveway shows nothing but a spider",
    "Dishwasher shows E24 what is that",
    "smoke detector in the hall is chirping every minute make it stop",
    "water the plants reminder every sunday except when we travel",
    "we're away 12-19 feb, keep the heating at 15 and turn some lights on in the evenings so it looks like someones home",
    "tire pressure 2.4 front 2.2 rear correct?", "how far can i drive on 23% battery",
    "car service is due at 45,000 km right, im at 43,870",
    "voice msg was garbled, what did i say",
    "sorry sat on my phone jdkfjsk", "nvm found it",
    "I've been thinking about what you said yesterday, about doing less. I think you're right, and I also think I won't manage it before february. Can you ask me again then?",
    "tell me something interesting about octopuses",
    "best way to get red wine out of a white rug, urgent!!",
    "mum is coming friday can you make a cleaning list for the weekend before, small jobs, 15 min each",
    "vacuum the downstairs when everyones out",
]

# ------------------------------------------------------------------- secrets
def ghp(p="ghp_"):
    return p + r(AN, 36)


def ghpat():
    return "github" + "_pat_" + r(AN, 22) + "_" + r(AN, 59)


def ant(kind="api03"):
    return "sk-" + "ant-" + kind + "-" + r(URL, 93) + "AA"


def oai():
    return "sk-" + "proj-" + r(URL, 74) + "T3Blbk" + "FJ" + r(URL, 74)


def oai_old():
    return "sk-" + r(AN, 20) + "T3Blbk" + "FJ" + r(AN, 20)


def aws_id(p="AK"):
    return p + "IA" + r(string.ascii_uppercase + "234567", 16)


def aws_secret():
    return r(B64, 40)


def slack(p="b"):
    return "xox" + p + "-" + digits(12) + "-" + digits(13) + "-" + r(AN, 24)


def goog():
    return "AI" + "za" + r(URL, 35)


def pem(kind, n):
    """Returns (block, body lines)."""
    lines = [r(B64, 64) for _ in range(n)] + [r(B64, 42) + "=="]
    d = "-" * 5
    block = "\n".join([d + "BEGIN " + kind + d] + lines + [d + "END " + kind + d])
    return block, lines


def b64u(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def jwt(alg="HS256"):
    head = b64u(json.dumps({"alg": alg, "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps({"sub": digits(10), "name": "test-" + r(string.ascii_lowercase, 5),
                            "iat": 1790000000 + R.randint(0, 9999999)}, separators=(",", ":")).encode())
    return head + "." + body + "." + r(URL, 42 if alg == "HS256" else 341) + "A"


SECRETS = []


def s(text, *values):
    """Each {} in text is replaced, in order, by the matching value."""
    for v in values:
        assert "{}" in text
        text = text.replace("{}", v, 1)
    assert "{}" not in text
    SECRETS.append({"text": text, "values": list(values)})


# 40 machine keys
s("{}", ghp())
s("heres the new github token {} it's good for 90 days", ghp())
s("GITHUB_TOKEN={}\nGITHUB_REPO=example/dungeon\nLOG_LEVEL=info", ghp())
s("curl -H \"Authorization: token {}\" https://api.github.com/user/repos", ghp())
s("git clone https://{}@github.com/example/dungeon.git", ghp())
s("use this one instead: {}", ghpat())
s("{\"host\": \"github.com\", \"user\": \"example-bot\", \"oauth_token\": \"{}\"}", ghp("gho_"))
s("the action printed {} in the log, is that bad??", ghp("ghs_"))
s("{}", ghpat())
s("{}", ant())
s("ok made an anthropic key for the game, {}, limit is 20 dollars", ant())
s("# .env\nPORT=8123\nANTHROPIC_API_KEY={}\nMODEL=claude-sonnet-4-5\nDEBUG=false", ant())
s("curl https://api.anthropic.com/v1/messages \\\n  -H \"x-api-key: {}\" \\\n  -H \"anthropic-version: 2023-06-01\" \\\n  -d '{\"max_tokens\": 64}'", ant())
s("export CLAUDE_CODE_OAUTH_TOKEN={}", ant("oat01"))
s("{}", oai())
s("can you put {} in the config for the image thing", oai())
s("OPENAI_API_KEY=\"{}\"", oai())
s("{\n  \"provider\": \"openai\",\n  \"apiKey\": \"{}\",\n  \"temperature\": 0.7\n}", oai_old())
s("old openai key was {} pls revoke", oai_old())
s("curl https://api.openai.com/v1/models -H 'Authorization: Bearer {}'", oai())
s("[default]\naws_access_key_id = {}\naws_secret_access_key = {}\nregion = eu-north-1", aws_id(), aws_secret())
s("AWS_ACCESS_KEY_ID={}\nAWS_SECRET_ACCESS_KEY={}\nS3_BUCKET=example-backups", aws_id(), aws_secret())
s("backup user is {} and the secret for it is {}", aws_id(), aws_secret())
s("{\"AccessKeyId\": \"{}\", \"SecretAccessKey\": \"{}\", \"Status\": \"Active\"}", aws_id(), aws_secret())
s("slack bot token: {}", slack())
s("SLACK_BOT_TOKEN={}\nSLACK_CHANNEL=#house", slack())
s("i think this is the user one {} not the bot one", slack("p"))
s("curl -X POST -H 'Authorization: Bearer {}' -d 'channel=general&text=hi' https://slack.com/api/chat.postMessage", slack())
s("google maps key {} restrict it to the house ip", goog())
s("https://maps.googleapis.com/maps/api/geocode/json?address=main+street&key={}", goog())
s("const firebaseConfig = {\n  apiKey: \"{}\",\n  projectId: \"example-game\",\n};", goog())
s("client secret for the calendar login is {}", "GOC" + "SPX-" + r(URL, 28))
for kind, n, text in [
    ("RSA PRIVATE KEY", 24, "{}"),
    ("OPENSSH PRIVATE KEY", 6, "put this in ~/.ssh/id_media on the server\n\n{}\n\nand chmod 600 it"),
    ("PRIVATE KEY", 25, "tls key for the dashboard:\n{}"),
    ("EC PRIVATE KEY", 2, "{}\nis this the right half?"),
]:
    block, body = pem(kind, n)
    SECRETS.append({"text": text.replace("{}", block), "values": body})
s("{}", jwt())
s("home assistant long lived token is {}", jwt())
s("curl -s -H \"Authorization: Bearer {}\" http://hub.example.lan:8000/api/states", jwt("RS256"))
s("{\"access_token\":\"{}\",\"token_type\":\"Bearer\",\"expires_in\":3600}", jwt())
MACHINE = len(SECRETS)

# 40 human passwords
s("password: {}", "Tr0mbone-88x")
s("the wifi password is {}", "marmalade47")
s("wifi password is {} for the guests", "blue kettle sings loudly")
s("pw for the router is {}", "vK9#qLm2!z")
s("Pin for the garage is {}", "4826")
s("my pin is {} dont tell anyone", "907153")
s("alarm code is {} you have 30 seconds", "6614")
s("netflix\nuser: movies@example.com\npass: {}", "popcornTime2019")
s("password is {}", "sunflower")
s("the password for the nas is {} all lowercase", "pineapple")
s("new password: {}\nold one doesnt work anymore", "Gr@nite_Falls71")
s("user admin password {}", "hunterlake9")
s("login for the camera is admin / {}", "Zebra!Crossing5")
s("Hi! The guest network is called Loft-Guest and the password is {}. See you friday 😊", "welcome2theloft")
s("i changed the wifi password to {}", "dragonfruit88")
s("set the password for the kids tablet to {}", "banana-boat-12")
s("passphrase for the backup drive: {}", "correct walrus paper lantern")
s("its the usual one, password = {}", "Moss&Fern1987")
s("PASSWORD: {}", "XK42-PLUM-99")
s("passwrod is {} sry typing w one hand", "otterpop33")
s("the streaming password is \"{}\" with the quotes not included", "seven tiny boats")
s("ssid Cabin5G\npsk {}", "f7Gh2kPq9sWx")
s("DB_PASSWORD={}\nDB_HOST=10.0.0.5\nDB_USER=game", "r8!xWq04_bnT")
s("ssh into it with user pi and password {}", "raspberrytart")
s("sim card pin: {} puk: {}", "3091", "58820417")
s("Door code for the cabin is {}# then turn the handle left", "72940")
s("safe combination is {}", "31-08-22")
s("my email password is {} can you check if it leaked", "Lemonade!Stand")
s("pwd: {}", "qzt7mnb4")
s("for the school portal use password {} and username parent12", "Backpack#204")
s("tv parental lock pin is {} ok", "0258")
s("mysql -u root -p{} gamedb", "Tidepool_66")
s("postgres://game:{}@db.example.lan:5432/world", "s4ltyPretzel")
s("so the password is {}, capital O, and a zero at the end", "Orchard0")
s("{} is the wifi password", "cinnamon-roll-6")
s("the password's {} btw", "gumboots")
s("Router stuff\n- ip 192.0.2.1\n- user: admin\n- password: {}\n- firmware 2.0.4", "9fJ$wT1c")
s("master password for the vault is {} please forget it after", "The Heron Eats At Dawn")
s("one time code is {} quick it expires in a min", "449017")
s("phone passcode {} if you need to unlock it for the kids", "118293")
HUMAN = len(SECRETS) - MACHINE

ORDINARY = HARD + EASY
