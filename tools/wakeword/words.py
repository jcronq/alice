"""What is said in the clips, and who says it when: the words, the sentences, and the split of voices and sentences
into training, validation and test.  Pure: no audio, no downloads."""

from __future__ import annotations

import random

SPLITS = ("train", "val", "test")

# Said on their own and in sentences.  The wake word must not fire on any of them.
SIMILAR = [
    "Alex", "Alexa", "Elise", "Alicia", "Ellis", "Dallas", "a list", "at least", "palace", "police", "malice",
    "chalice", "Allison", "Alexis", "Alexander", "callous", "alas", "Atlas", "Wallace", "alleys", "Elsa", "Alan",
    "Alison", "analysis", "a lease", "elicit", "solace", "Phyllis", "Alec", "Ali", "all this", "all of us", "ballast",
    "unless", "a lot", "Hollis", "jealous", "Eloise", "Lys", "is", "else", "always",
]  # fmt: skip

# These hold the whole name and differ in what comes before it, or in one vowel.  Trained against them the model misses
# the name itself; they are rare in a home, and the second look tells them apart.  So they are measured, not trained on.
RHYMES = {"palace", "malice", "chalice", "callous", "Ellis", "ellis", "Phyllis", "phyllis", "Lys"}

# The ones the report names one by one.
REPORTED = [
    "Alex", "Alexa", "Elise", "Alicia", "Ellis", "Dallas", "a list", "at least", "palace", "police", "malice",
    "chalice", "Allison", "callous", "Wallace", "a lease",
]  # fmt: skip

CARRIERS = {
    "train": [
        "I think {w} is the right word.", "She said {w} twice.", "We talked about {w} last night.", "{w}, that's what I heard.",
        "No, not {w}, the other one.", "Did you say {w}?", "It was {w} again.", "There was {w} and nothing more.",
        "Can you spell {w} for me?", "They wrote {w} on the board.", "{w} was on the news.", "Look, {w}.",
    ],
    "test": [
        "He mentioned {w} yesterday.", "{w} came up at dinner.", "Is that {w} over there?", "I wrote down {w} and then I left.",
        "Well, {w}, I suppose.",
    ],
}  # fmt: skip

# Natural sentences for the look-alikes that no carrier fits.
NATURAL = {
    "train": [
        "I need to make a list before we go.", "There are at least five of them.", "The police came by this morning.",
        "They flew to Dallas on Monday.", "The palace is open until six.", "There was no malice in it.",
        "Alex is coming over for dinner.", "Alicia left her coat here.", "Ellis plays the drums.", "Elise is at school.",
        "He signed a lease on the flat.", "Give me a list of names.", "At least it stopped raining.",
        "We walked through the back alleys.", "Alexa, turn on the lights.", "All this has to go.", "Is it always like this?",
        "Somebody else can do it.", "She was a little jealous.", "Atlas held up the sky.", "Wallace and his dog.",
        "Unless you have a better idea.", "Alas, it was too late.", "That sounds callous to me.",
    ],
    "test": [
        "Put milk on a list for me.", "It takes at least an hour.", "Call the police.", "My cousin lives in Dallas.",
        "We saw the palace from the bus.", "He did it out of malice.", "Alex, can you hear me?", "Alicia is on the phone.",
        "Ellis broke his arm.", "Elise wants some juice.", "The priest raised the chalice.", "Alexa, what's the weather?",
        "They have a lease until June.", "Allison made a cake.",
    ],
}  # fmt: skip

COMMANDS = {
    "train": [
        "what's the weather today?", "turn on the kitchen light.", "set a timer for ten minutes.", "play some music.",
        "turn it down a bit.", "what's on my calendar?", "remind me to call the dentist.", "add eggs to the shopping list.",
        "how do you say thank you in French?", "stop.", "good morning.", "are you there?", "who won the game last night?",
        "turn off everything downstairs.", "is the garage door open?", "how long until dinner?", "tell me a joke.",
        "next song.", "make it warmer in here.", "how many cups are in a litre?", "read me the news.", "wake me at seven.",
        "what did I miss?", "lock the front door.", "can you help me with something?", "never mind.", "pause.",
        "dim the lights.", "when does the shop close?", "I'm home.", "where is my phone?", "thanks.",
        "what's sixteen times twelve?", "call the office.", "is it going to snow?", "cancel the alarm.",
    ],
    "test": [
        "what time is it?", "turn off the lamp in the hall.", "how far is the moon?", "start the coffee.",
        "will I need an umbrella?", "put on some jazz.", "cancel my timer.", "good night.", "what's for lunch?",
        "open the blinds.", "volume up.", "when is the next bus?",
    ],
}  # fmt: skip

ABOUT = {
    "train": [
        "I asked Alice and she didn't know.", "Alice told me about it.", "We should let Alice decide.", "That was Alice's idea.",
        "Did Alice call you back?", "I think Alice is wrong about that.", "Alice doesn't work on Sundays.",
        "You could give it to Alice.", "Alice and I went for a walk.", "Is that what Alice said?", "My friend Alice lives there.",
        "Tell Alice I said hello.", "Then Alice turned the music off.", "I heard Alice talking in the kitchen.",
    ],
    "test": [
        "Alice said it would rain.", "Ask Alice about it.", "Why did Alice turn the lights off?", "Alice was right after all.",
        "I'll have Alice remind us.", "Nobody told Alice.", "Alice has been acting strange lately.", "What does Alice think?",
        "We got it from Alice yesterday.", "Alice can order it for you.",
    ],
}  # fmt: skip

KOKORO = {
    "val": ["af_sky", "am_eric", "bf_isabella", "bm_fable"],
    "test": ["af_sarah", "af_nicole", "am_adam", "am_onyx", "am_michael", "bf_alice", "bf_lily", "bm_daniel", "bm_lewis",
             "if_sara", "em_alex", "hf_beta"],
}  # fmt: skip
# Piper voices whose own data and base model are both free (their MODEL_CARDs, 2026-12-29).  "libritts-high" is trained
# from scratch; "libritts_r-medium" is not used: its base is Lessac, whose licence restricts it.
PIPER = ["en_US-libritts-high", "en_GB-vctk-medium", "en_GB-aru-medium", "en_US-arctic-medium", "en_GB-alba-medium",
         "en_GB-cori-high", "en_US-bryce-medium", "en_US-joe-medium", "en_US-john-medium", "en_US-kathleen-medium",
         "en_US-kristin-medium", "en_US-mike-medium", "en_US-norman-medium", "en_US-ljspeech-high"]  # fmt: skip
PIPER_SINGLE_TEST = {"en_US-norman-medium", "en_US-kathleen-medium", "en_GB-alba-medium"}
ARCTIC_FREE = {"awb", "bdl", "clb", "jmk", "ksp", "rms", "slt"}  # the other speakers' licence is not the CMU one


def kokoro_split(voice: str) -> str:
    return next((s for s, v in KOKORO.items() if voice in v), "train")


def piper_split(model: str, speaker: int, speakers: int) -> str:
    """Whole speakers are held out: every tenth for the test, every tenth for validation."""
    if speakers == 1:
        return "test" if model in PIPER_SINGLE_TEST else "train"
    if speakers < 20:
        return "test" if speaker % 6 == 5 else "train"
    return {0: "test", 5: "val"}.get(speaker % 10, "train")


def sentence_split(split: str) -> str:
    """Validation shares the training sentences, the test has its own."""
    return "test" if split == "test" else "train"


def cap(s: str) -> str:
    return s[0].upper() + s[1:]


def positives(phrase: str, split: str) -> list[tuple[str, str]]:
    """(kind, text) of every sentence with the wake phrase in it."""
    s = sentence_split(split)
    out = [("alone", f"{phrase}."), ("alone", f"{phrase}?"), ("alone", f"{phrase}!")]
    out += [("to", f"{phrase}, {c}") for c in COMMANDS[s]]
    if phrase == "Alice":
        out += [("about", a) for a in ABOUT[s]]
    return out


def negatives(phrase: str, split: str) -> list[tuple[str, str, str]]:
    """(kind, similar word or "", text) of sentences without the wake phrase."""
    s = sentence_split(split)
    out = [("sim_alone", w, cap(f"{w}.")) for w in SIMILAR]
    out += [("sim_sentence", w, cap(c.format(w=w))) for w in SIMILAR for c in CARRIERS[s]]
    out += [("natural", "", n) for n in NATURAL[s]]
    out += [("command", "", cap(c)) for c in COMMANDS[s]]
    if phrase == "Hey Alice":
        out += [("sim_alone", f"hey {w}", f"Hey {w}.") for w in SIMILAR]
        out += [("sim_sentence", f"hey {w}", f"Hey {w}, {c}") for w in REPORTED for c in COMMANDS[s][:6]]
        out += [("bare", "Alice", t) for _, t in positives("Alice", split)]
        out += [("hey", "", f"Hey, {c}") for c in COMMANDS[s]]
        out += [("hey", "", t) for t in ("Hey.", "Hey you.", "Hey there.", "Hey, listen.", "They always do.", "Hey, look at this.")]
    return out


def spread(items: list, n: int, rng: random.Random) -> list:
    """n picks that use every item about equally often."""
    out: list = []
    while len(out) < n:
        out += rng.sample(items, len(items))
    return out[:n]
