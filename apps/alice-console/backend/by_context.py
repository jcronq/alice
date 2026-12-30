"""Which way a word is meant that is spelled one way and said two: "I live here", "it's live".

eSpeak looks a little at the words around and is wrong about one in four of these. Here a few rules
by the neighbouring words decide, for the words in ``WORDS`` only; what eSpeak makes of the rest of the
sentence stays as it is, and where it has the word right already, the sentence comes out untouched.
The list of say_as.py goes first: a word that stands there never gets here.

Most of these words are one question: is it a verb here? ``_verb`` says yes, no or don't know, and then
the usual reading counts. What parts of speech can't tell ("used to", a "bass" that is a fish, "read"
in the past) has a function of its own. Everything is small word lists, so it takes well under a
millisecond and no memory. How often it is right, and what was tried instead: docs/components/say_as.md;
the sentences it is measured with: tests/fixtures/homographs.txt.
"""
from __future__ import annotations

import re
from typing import Callable, NamedTuple


def _w(words: str) -> frozenset[str]:
    return frozenset(words.split())


# ─── small words ─────────────────────────────────────────────────────────

SUBJECT = _w("i you we they who")
OBJECT = _w("me him us them it myself yourself himself herself itself ourselves yourselves themselves")
THIRD = _w("he she it this that nobody everybody somebody anybody everyone someone anyone everything something "
           "nothing anything one who which")
ANYONE = _w("nobody everybody somebody anybody everyone someone anyone everything something nothing anything")
POSSESSIVE = _w("my your his her its our their whose 'S")
DETERMINER = POSSESSIVE | _w("a an the this that these those no some any every each another either neither what "
                             "more most much less few fewer several many other enough such own both all")
OPENS = POSSESSIVE | _w("a an the this that these those every each another")           # begins an object: "record the show"
SEVERAL = _w("two three four five six seven eight nine ten several many few these those both all")
NUMBER = SEVERAL | _w("one first second third fourth fifth last next")
BE = _w("is are was were be been being am 's 're 'm isn't aren't wasn't weren't ain't")
HAVE = _w("have has had having 've haven't hasn't hadn't")
DO = _w("do does did don't doesn't didn't")
MODAL = _w("can could will would shall should may might must 'll 'd can't couldn't won't wouldn't shouldn't cannot "
           "mustn't gonna wanna gotta let's lets please")
AUXILIARY = DO | MODAL
FINITE = BE | HAVE | MODAL | DO | _w("got gets went goes came comes took takes looks looked needs costs ended ends "
                                     "seems failed fails finished means say says works worked take need cost look come go get start stop arrive")
PREPOSITION = _w("of in on at for with from by about into onto over under after before through during without "
                 "between against than as like per via off out up down around until since near")
JOIN = _w("and or but then so if when because while once")
STOP = _w(". , ; : ! ? — … ( ) \"")
#: Between the verb and what belongs to it.
SKIP = _w("just also always never still only really even not usually already often probably actually ever now "
          "sometimes maybe simply quickly slowly automatically finally currently both almost quite rather n't")
NO_ADVERB = _w("family early daily weekly monthly yearly only reply supply italy july assembly fly friendly lovely ugly silly holy "
               "rely apply nightly hourly lonely likely jelly belly billy sally emily kelly")
ADJECTIVE = _w("old new big small good bad great nice real whole full easy hard short long strong light deep quiet busy "
               "best better worst early late high low free fresh fast slow rough recent red main sharp clean safe open "
               "strange spare extra single different important local public private future personal heavy huge little "
               "tiny young right wrong latest quick own same only similar")
PEOPLE = _w("people kids children men women folks parents fish guys teens police")
SINGULAR_S = _w("this is was has as us its his gas bus lens series class glass always perhaps yes less unless plus address access "
                "process business progress success boss loss news sales sports")


VERB_S = _w("sells takes gets makes gives sends keeps wants likes loves hates avoids needs shows sees finds holds brings buys "
            "collects reads writes runs plays puts lets calls asks tells knows thinks feels helps starts turns moves offers covers "
            "sounds looks seems tastes smells stays works contains includes creates causes means says uses adds removes requires supports allows")


def _plural(w: str) -> bool:
    if w in VERB_S:
        return False
    return w in PEOPLE or w.endswith(("children", "women")) or (w.endswith("s") and len(w) > 3 and w not in SINGULAR_S and not w.endswith(("ss", "us", "is")))


def _adjective(w: str) -> bool:
    return w in ADJECTIVE or (len(w) > 5 and w.endswith(("al", "ous", "ive", "ful", "less", "ic", "able", "ible", "ary", "est")))


class Place(NamedTuple):
    """A word in its sentence."""
    words: list[str]     # small letters, marks and "'s" for themselves
    raw: list[str]
    at: int

    def __call__(self, d: int) -> str:
        i = self.at + d
        return self.words[i] if 0 <= i < len(self.words) else "."

    @property
    def before(self) -> int:
        """How far back the word before it is, without "just", "always", …"""
        d = -1
        while self(d) in SKIP or self(d).endswith("ly") and self(d) not in NO_ADVERB:
            d -= 1
        return d

    def any(self, words: frozenset[str]) -> bool:
        return not words.isdisjoint(self.words)

    def asked(self) -> str:
        """The verb of a question or of "let", with only who does it in between: "did the fan ‹produce›"."""
        d, n = self.before, 0
        if self(d) in SUBJECT | OBJECT | ANYONE | _w("he she this that"):
            opener = self(d - 1)
            return opener if opener in AUXILIARY | BE | HAVE | _w("let make") else ""
        if self(d) in DETERMINER:
            return ""
        while n < 4 and self(d) not in STOP | JOIN | PREPOSITION | FINITE | OBJECT | SUBJECT:
            if self(d) in OPENS and n:
                opener = self(d - 1)
                return opener if opener in AUXILIARY | HAVE | _w("let") else ""
            d, n = d - 1, n + 1
        capital = self.raw[self.at + d + n][:1].isupper() if n == 1 and self.at + d + n >= 0 else False
        return self(d) if (capital or n and _plural(self(d + n))) and self(d) in DO | MODAL | HAVE | _w("let") else ""


def _verb(p: Place) -> bool | None:
    """Is a word in its plain form a verb here ("record", "use")? None: can't tell."""
    d = p.before
    b, b2, n = p(d), p(d - 1), p(1)
    object_follows = n in OPENS or n in OBJECT
    if b == "to":
        return b2 not in _w("due according thanks close next addition access back similar") or object_follows
    if b in AUXILIARY:
        return not (p(d - 1) in STOP and n in BE)                     # "Will wind be a problem?"
    if b == "that" and (_plural(b2) or b2 in _w("ones those")):
        return True                                                   # "things that use power"
    if b in _w("which others") and b2 not in STOP or b in _w("some many few most all both") and object_follows:
        return True
    if b in SUBJECT and not (b == "you" and b2 == "thank"):
        return p.asked() not in BE
    if b == "better" and b2 in _w("'d had you we i") or b in OBJECT and b2 == "of":
        return True                                                   # "we'd better use it", "most of them use it"
    if b in _w("two both all") and b2 in _w("you we they us those these"):
        return True
    if b in OBJECT | {"her"} and b2 in _w("let lets help watch have make see hear"):
        return True
    if p.asked() in AUXILIARY | {"let"} and n not in FINITE:
        return True
    if b in _w("help helps helped"):
        return True
    if b in _w("go come try"):
        return object_follows or None
    if b in _w("these those") and (n in STOP or n in _w("with every")):
        return True
    if b in DETERMINER or b in NUMBER or b in ADJECTIVE or b in BE:
        return False
    if b in PREPOSITION and b not in _w("up out") or b in HAVE:
        return False
    if b in STOP or b in JOIN:
        return True if object_follows or b == "." and n == "to" and p(0) != "subject" else None
    if n in FINITE or n == "of":
        return False
    if object_follows and n not in _w("this that"):
        return True
    if _adjective(b):
        return False
    if d < -1:
        return True                                                   # "the panels often produce power"
    return _plural(b)


def _verb_s(p: Place) -> bool | None:
    """The same for one that ends in s ("records", "uses")."""
    d = p.before
    b, b2, n = p(d), p(d - 1), p(1)
    if b in THIRD:
        return True
    if b in DETERMINER or b in NUMBER or b in ADJECTIVE or b in PREPOSITION or b in BE | HAVE | AUXILIARY | {"to"}:
        return False
    if b in STOP or b in JOIN:
        if b in _w("and but") and n not in STOP | JOIN | PREPOSITION | FINITE | OPENS:
            return None                                               # "it runs and uses less power"
        return n in OPENS and b != "."
    if n in FINITE or n == "of":
        return False
    if n in OPENS or n in OBJECT or d < -1:
        return True
    if _adjective(b) or _plural(b) and b2 not in _w("this that every each"):
        return False
    if p.raw[p.at + d][:1].isupper():
        return True if p(d - 1) not in STOP else None                 # "and Mike lives out west"
    if p(0) == "conflicts" and n == "with":
        return True
    while d > -5 and p(d) not in DETERMINER and p(d) not in STOP:
        d -= 1
    if p(d) in OPENS and p(d) not in _w("these those"):               # "the heart contracts", but "keep the tax records"
        return p(d - 1) in STOP | JOIN | _w("where how what until") or None
    return None


# ─── words that need more than that ──────────────────────────────────────

def _if_verb(verb: str, other: str, usual: str | None = None) -> Callable[[Place], str]:
    def how(p: Place) -> str:
        test = (_verb_s if p(0).endswith("s") and p(0) != "progress" else _verb)(p)
        return (usual or other) if test is None else verb if test else other
    return how


def _live(p: Place) -> str:
    d = p.before
    b, n = p(d), p(1)
    if n in _w("music stream streams data video audio show shows tv feed feeds traffic server servers site chat view "
               "version mode system update updates camera event events wire and"):
        return "adj" if n != "and" or b in BE else "verb"
    if b in BE | _w("go goes went going gone it him them"):
        return "verb" if b in OBJECT and p(d - 1) == "of" or b in OBJECT and p.asked() in AUXILIARY | {"let"} else "adj"
    if b in STOP | JOIN:
        return "verb" if n in OPENS or b == "and" and n in _w("in there here with near") else "adj"
    if b in SEVERAL and n in _w("in there here with near on together alone happily"):
        return "verb"
    return "verb" if _verb(p) else "adj"


def _lives(p: Place) -> str:
    if p(p.before) in _w("save saves saved saving cost costs change changes changed changing lose lost risk ruin ruined "
                          "family entire unlimited daily everyday"):
        return "noun"
    if p(p.before) in _w("and but , )") and p(1) in _w("in on with there here at near alone by"):
        return "verb"
    return _if_verb("verb", "noun", "verb")(p)


#: What says that something is over, and what says that it is a habit.
PAST = _w("yesterday ago earlier was were had did found said told went got came saw thought made took bought sent gave knew kept")
HABIT = _w("every always usually often sometimes daily never if when while whenever as until can will")
IS_READ = _w("marked left mark")


def _read(p: Place) -> str:
    d = p.before
    b, b2, n = p(d), p(d - 1), p(1)
    asked = p.asked()
    others = [w for i, w in enumerate(p.words) if i != p.at]
    past = (not PAST.isdisjoint(others) or re.search(r"\blast (night|week|month|year|time|\w+day)|\bthis morning|\bjust read",
            " ".join(p.words)) is not None or any(len(w) > 4 and w.endswith("ed") and w not in _w("need speed") for w in others))
    if b in {"to", "let"} | AUXILIARY - {"'d"} or asked in AUXILIARY | {"let", "make"}:
        return "now"
    if b == "'d":
        return "past" if past or p(-1) in _w("already never just ever") else "now"
    if b in BE | HAVE or n == "by" or b == "as" and b2 in IS_READ or asked in HAVE or b in _w("get gets got well"):
        return "past"
    if b == "on" and b2 in IS_READ:
        return "past"
    if b in OBJECT | {"her"} and b2 in _w("have help watch hear make"):
        return "now"
    if b in THIRD:
        return "past"
    if b in DETERMINER or _adjective(b) or b in PREPOSITION:
        return "now"
    if b in STOP | JOIN:
        return "past" if past and (b != "." or n in OBJECT) else "now"
    if b in SUBJECT:
        if past:
            return "past"
        if not HABIT.isdisjoint(p.words[:p.at]) or not _w("every daily sometimes").isdisjoint(p.words):
            return "now"
        return "past" if n.isdigit() or n in OPENS | OBJECT | STOP | SEVERAL | _w("through about somewhere some all") else "now"
    return "now" if _plural(b) and not past else "past"


def _lead(p: Place) -> str:
    b, n = p(p.before), p(1)
    if n in _w("pipe pipes paint solder poisoning acid weight weights shot free levels dust glass"):
        return "metal"
    if (b == "of" or b in STOP) and n in STOP | JOIN | FINITE | PREPOSITION - {"by"}:
        return "metal"
    about = p.any(_w("water paint pipe pipes solder metal metals copper poison heavy toxic radon mercury weights traces test made"))
    return "metal" if about and b not in DETERMINER - _w("any no some much") | MODAL | SUBJECT | DO | {"to"} and n != "to" and not _adjective(b) else "verb"


def _wind(p: Place) -> str:
    b, n = p(p.before), p(1)
    along = n in OPENS or n in OBJECT or n in _w("down up things back through around along uphill between")
    if b == "to":
        return "verb" if along else "noun"
    if b in STOP | JOIN or b in _w("go start"):
        return "verb" if n in _w("down up it them the") and p(2) not in _w("to") else "noun"
    return "verb" if _verb(p) else "noun"


def _winds(p: Place) -> str:
    return _if_verb("verb", "noun", "verb" if p(1) in _w("down up back through around along its") else "noun")(p)


def _wound(p: Place) -> str:
    b, n = p(p.before), p(1)
    if n == "up" or b in SUBJECT or b in _w("he she it") or b in BE and n in _w("tight tightly around on onto"):
        return "past"
    return "past" if (n in OPENS or n in _w("around through down")) and b not in DETERMINER | PREPOSITION | STOP and not _adjective(b) else "noun"


CRYING = _w("eye eyes cheek cheeks shed wipe wiped cry cried crying sad joy single sob brush brushed face fell gas duct ducts")
TORN = _w("wear shoulder knee muscle ligament tendon meniscus acl retinal cartilage screen page paper fabric shirt pants jeans bag seat hole patch")


def _tear(p: Place) -> str:
    b, n = p(p.before), p(1)
    if n in _w("gas duct ducts drop drops"):
        return "cry"
    noun = b in DETERMINER | NUMBER | PREPOSITION or _adjective(b)
    if (_verb_s if p(0) == "tears" else _verb)(p) or not noun and n in _w("up down off out apart it through easily open"):
        return "rip"
    if p.any(TORN) and not p.any(CRYING):
        return "rip"
    return "rip" if p(0) == "tear" and n == "in" and not p.any(CRYING) else "cry"


def _close(p: Place) -> str:
    d = p.before
    b, n = p(d), p(1)
    if n == "of" and b in _w("the a"):
        return "verb"
    if b == "to" and n in _w("friends family"):
        return "near"
    if b in STOP | JOIN:
        return "near" if n in STOP | _w("to enough by but together second behind friends call and") else "verb"
    if b == "a" and p(d - 1) == "to":
        return "verb"                                                 # "it came to a close"
    if n in _w("to enough") and b not in AUXILIARY:
        return "near"
    return "verb" if _verb(p) else "near"


def _use(p: Place) -> str:
    d = p.before
    if p(d) == "to" and (p(d - 1) == "put" or p(d - 2) == "put") and p(1) in STOP | {"again"}:
        return "noun"
    if p(1) == "to" and p(d) in _w("did didn't") | SUBJECT and (p(d) in DO or p(d - 1) in DO):
        return "to"                                                   # "did you use to"
    if p(d) in STOP | JOIN:
        return "noun" if p(1) == "of" else "verb"
    return "verb" if _verb(p) else "noun"


def _uses(p: Place) -> str:
    return "noun" if p(p.before) in STOP and p(1) in _w("of for include are") else _if_verb("verb", "noun", "verb")(p)


def _used(p: Place) -> str:
    """"I used to go" and "she's used to it", but "a knife is used to cut"."""
    if p(1) != "to":
        return "verb"
    d = p.before
    b, who, n = p(d), p(d - 1), p(2)
    if b in BE and who not in _w("i you we they he she who") or b in BE and p.asked() in BE:
        ing = n.endswith("ing") and n not in _w("bring ring sing string swing")
        return "to" if n in OPENS | OBJECT | POSSESSIVE | _w("you being having") or ing or (
            _adjective(n) and n not in _w("open clean clear light separate slow")) else "verb"
    return "to"


def _minute(p: Place) -> str:
    if p(1) in _w("detail details particle particles amount amounts trace traces crack cracks quantities scratches flaw flaws"):
        return "tiny"
    return "tiny" if p(-1) in BE | _w("so very of with some in") else "time"        # a time has "a", "the" or a number


def _record(p: Place) -> str:
    if p(-1) in STOP | JOIN and p(1) in _w("high highs low lows label player players store number breaking time heat cold rain snow"):
        return "noun"
    return _if_verb("verb", "noun")(p)


def _present(p: Place) -> str:
    if _plural(p(-1)) and p(1) in STOP | _w("in at on"):
        return "noun"                                                 # "all the kids present"
    return _if_verb("verb", "noun")(p)


def _content(p: Place) -> str:
    d = p.before
    b, n = p(d), p(1)
    if b in _w("there here") or p(d - 1) in _w("there here") and b in BE:
        return "noun"
    if b in BE | _w("seem seems seemed look looks looked feel feels felt stay stayed sound sounds sounded perfectly quite") or b in SUBJECT:
        return "happy"
    return "happy" if n in _w("with to") and b not in DETERMINER else "noun"


def _bow(p: Place) -> str:
    take = _w("take took takes taking taken gave deep")
    if any(p(-i) in take for i in (1, 2, 3)) or p.any(_w("boat ship kayak canoe stern")) or p(1) == "out":
        return "bend"
    if p(1) in _w("before down") and p(-1) not in DETERMINER:
        return "bend"
    return "bend" if _verb(p) else "knot"


def _bass(p: Place) -> str:
    fish = p.any(_w("fish fishing caught catch lake river pond grilled fried sea striped fillet lemon hook trout bait largemouth biting bite bites"))
    music = p.any(_w("guitar play plays played playing drum drums treble song loud line clef volume speaker speakers boost player"))
    return "fish" if fish and not music else "music"


def _dove(p: Place) -> str:
    b, n = p(p.before), p(1)
    if b in SUBJECT or b in THIRD and b not in _w("this that one which"):
        return "past"
    into = n in _w("in into right off deep under for down straight headfirst back")
    return "past" if into and b not in DETERMINER | NUMBER | STOP and not _adjective(b) and b != "mourning" else "bird"


def _sow(p: Place) -> str:
    b = p(p.before)
    return "pig" if b in DETERMINER or _adjective(b) else "verb"


def _invalid(p: Place) -> str:
    b, n = p(-1), p(1)
    who = n in STOP | FINITE | JOIN | PREPOSITION | _w("for who mother father wife husband aunt uncle son") or n.endswith("ed")
    return "person" if who and (b in _w("an the") or b in POSSESSIVE) else "adj"


def _refuse(p: Place) -> str:
    if p(1) in _w("collection bin bins pile truck"):
        return "noun"
    b = p(p.before)
    return "noun" if b in DETERMINER - {"all", "both"} or b in PREPOSITION or _adjective(b) or b in VERB_S or b.endswith("ing") or p(1) in _w("is goes") else "verb"


def _does(p: Place) -> str:
    b = p(-1)
    herd = p.any(_w("buck bucks fawn fawns deer herd"))
    return "deer" if b in _w("the two three four five six several") and p(-2) != "of" or herd and b in _w("and some many") else "verb"


def _permits(p: Place) -> str:
    if p(-1) in _w("weather time space money budget law"):
        return "verb"
    return _if_verb("verb", "noun")(p)


def _produce(p: Place) -> str:
    if p(1) in _w("aisle section stand department bin drawer"):
        return "noun"
    return _if_verb("verb", "noun", "verb")(p)


def _adjective_first(p: Place) -> str:
    """"separate", "perfect", "moderate": a verb only where it can't be otherwise."""
    b, n = p(p.before), p(1)
    if b in STOP | JOIN:
        return "verb" if n in OPENS | OBJECT | {"between"} else "other"
    if p(-1).endswith("ly") and p(-1) not in NO_ADVERB and p(1) not in OPENS | OBJECT:
        return "other"                                                # "fairly elaborate"
    if b == "to" and (p(p.before - 1) in _w("low mild minor weak light slow") or n in PREPOSITION - {"with"}):
        return "other"                                                # "low to moderate"
    return "verb" if (b not in OBJECT or p.asked() == "let" or p(p.before - 1) in _w("let help")) and _verb(p) else "other"


def _resume(p: Place) -> str:
    if p(1) in _w("button point playback command feature"):
        return "verb"
    return _if_verb("verb", "noun", "verb")(p)


def _polish(p: Place) -> str:
    first = p(-1) in STOP
    if p.raw[p.at][:1].isupper() and not (first and p(1) in OPENS | OBJECT | _w("up off")):
        return "Polish" if not p.raw[p.at].isupper() or not first else "verb"
    return "verb"


def _console(p: Place) -> str:
    named = p.at + 1 < len(p.raw) and p.raw[p.at + 1][:1].isupper()
    someone = p(1) in OPENS | OBJECT | _w("each everyone someone") or named
    return "verb" if someone and _verb(p) is not False else "noun"


def _supposed(p: Place) -> str:
    return "to" if p(1) == "to" else "verb"


# ─── the words ───────────────────────────────────────────────────────────

class Word(NamedTuple):
    which: Callable[[Place], str]
    said: dict[str, str]          # reading → phonemes, as eSpeak writes them


def _pairs() -> dict[str, Word]:
    out = {}
    for line in """
        record ɹˈɛkɚd ɹᵻkˈɔːɹd
        present pɹˈɛzənt pɹɪzˈɛnt
        object ˈɑːbdʒɛkt ɑːbdʒˈɛkt
        project pɹˈɑːdʒɛkt pɹədʒˈɛkt
        permit pˈɜːmɪt pɚmˈɪt
        conduct kˈɑːndʌkt kəndˈʌkt
        contract kˈɑːntɹækt kəntɹˈækt
        conflict kˈɑːnflɪkt kənflˈɪkt
        contest kˈɑːntɛst kəntˈɛst
        construct kˈɑːnstɹʌkt kənstɹˈʌkt
        contrast kˈɑːntɹæst kəntɹˈæst
        compound kˈɑːmpaʊnd kəmpˈaʊnd
        combine kˈɑːmbaɪn kəmbˈaɪn verb
        convert kˈɑːnvɜːt kənvˈɜːt verb
        console kˈɑːnsoʊl kənsˈoʊl
        estimate ˈɛstᵻmət ˈɛstᵻmˌeɪt
        duplicate dˈuːplᵻkət dˈuːplᵻkˌeɪt
        advocate ˈædvəkət ˈædvəkˌeɪt
        coordinate koʊˈɔːɹdᵻnət koʊˈɔːɹdɪnˌeɪt
        associate ɐsˈoʊsɪət ɐsˈoʊsɪˌeɪt
        delegate dˈɛlɪɡət dˈɛlɪɡˌeɪt
        graduate ɡɹˈædʒuːət ɡɹˈædʒuːˌeɪt
        increase ˈɪŋkɹiːs ɪŋkɹˈiːs
        decrease dˈiːkɹiːs dᵻkɹˈiːs
        import ˈɪmpɔːɹt ɪmpˈɔːɹt
        export ˈɛkspɔːɹt ɛkspˈɔːɹt
        update ˈʌpdeɪt ʌpdˈeɪt
        upgrade ˈʌpɡɹeɪd ʌpɡɹˈeɪd
        subject sˈʌbdʒɛkt səbdʒˈɛkt
        survey sˈɜːveɪ sɚvˈeɪ
        transfer tɹˈænsfɜː tɹænsfˈɜː
        transport tɹˈænspɔːɹt tɹænspˈɔːɹt
        progress pɹˈɑːɡɹɛs pɹəɡɹˈɛs
        protest pɹˈoʊtɛst pɹətˈɛst
        suspect sˈʌspɛkt səspˈɛkt verb
        insert ˈɪnsɜːt ɪnsˈɜːt verb
        reject ɹˈiːdʒɛkt ɹᵻdʒˈɛkt verb
        refund ɹˈiːfʌnd ɹᵻfˈʌnd
        rebel ɹˈɛbəl ɹᵻbˈɛl
        extract ˈɛkstɹækt ɛkstɹˈækt verb
        digest dˈaɪdʒɛst daɪdʒˈɛst
        attribute ˈætɹɪbjˌuːt ɐtɹˈɪbjuːt
        insult ˈɪnsʌlt ɪnsˈʌlt
        rerun ɹˈiːɹʌn ɹᵻɹˈʌn
        invite ˈɪnvaɪt ɪnvˈaɪt verb
        torment tˈɔːɹmɛnt tɔːɹmˈɛnt
        abuse ɐbjˈuːs ɐbjˈuːz
        misuse mɪsjˈuːs mɪsjˈuːz
        excuse ɛkskjˈuːs ɛkskjˈuːz
        house hˈaʊs hˈaʊz
    """.split("\n"):
        if not line.strip():
            continue
        word, noun, verb, *usual = line.split()
        how = _if_verb("verb", "noun", *usual)
        out[word] = Word(how, {"noun": noun, "verb": verb})
        if word not in ("house", "progress", "digest"):
            s = "ᵻz" if noun.endswith("s") else "s" if noun[-1] in "tkp" else "z"
            out[word + "s"] = Word(_if_verb("verb", "noun"), {"noun": noun + s, "verb": verb + ("ᵻz" if verb.endswith(("s", "z")) else s)})
    return out


WORDS: dict[str, Word] = _pairs()
WORDS["record"] = Word(_record, WORDS["record"].said)
WORDS["present"] = Word(_present, WORDS["present"].said)
WORDS["permits"] = Word(_permits, WORDS["permits"].said)
WORDS["console"] = Word(_console, WORDS["console"].said)
WORDS.update({
    "live": Word(_live, {"verb": "lˈɪv", "adj": "lˈaɪv"}),
    "lives": Word(_lives, {"verb": "lˈɪvz", "noun": "lˈaɪvz"}),
    "read": Word(_read, {"now": "ɹˈiːd", "past": "ɹˈɛd"}),
    "lead": Word(_lead, {"verb": "lˈiːd", "metal": "lˈɛd"}),
    "wind": Word(_wind, {"noun": "wˈɪnd", "verb": "wˈaɪnd"}),
    "winds": Word(_winds, {"noun": "wˈɪndz", "verb": "wˈaɪndz"}),
    "wound": Word(_wound, {"noun": "wˈuːnd", "past": "wˈaʊnd"}),
    "tear": Word(_tear, {"cry": "tˈɪɹ", "rip": "tˈɛɹ"}),
    "tears": Word(_tear, {"cry": "tˈɪɹz", "rip": "tˈɛɹz"}),
    "close": Word(_close, {"near": "klˈoʊs", "verb": "klˈoʊz"}),
    "use": Word(_use, {"noun": "jˈuːs", "verb": "jˈuːz", "to": "jˈuːs"}),
    "uses": Word(_uses, {"noun": "jˈuːsᵻz", "verb": "jˈuːzᵻz"}),
    "used": Word(_used, {"verb": "jˈuːzd", "to": "jˈuːst"}),
    "supposed": Word(_supposed, {"verb": "səpˈoʊzd", "to": "səpˈoʊst"}),
    "minute": Word(_minute, {"time": "mˈɪnɪt", "tiny": "maɪnˈuːt"}),
    "content": Word(_content, {"noun": "kˈɑːntɛnt", "happy": "kəntˈɛnt"}),
    "desert": Word(_if_verb("verb", "noun"), {"noun": "dˈɛzɚt", "verb": "dᵻzˈɜːt"}),
    "bow": Word(_bow, {"knot": "bˈoʊ", "bend": "bˈaʊ"}),
    "bass": Word(_bass, {"music": "bˈeɪs", "fish": "bˈæs"}),
    "dove": Word(_dove, {"bird": "dˈʌv", "past": "dˈoʊv"}),
    "sow": Word(_sow, {"verb": "sˈoʊ", "pig": "sˈaʊ"}),
    "does": Word(_does, {"verb": "dˈʌz", "deer": "dˈoʊz"}),
    "invalid": Word(_invalid, {"adj": "ɪnvˈælɪd", "person": "ˈɪnvəlɪd"}),
    "refuse": Word(_refuse, {"verb": "ɹᵻfjˈuːz", "noun": "ɹˈɛfjuːs"}),
    "produce": Word(_produce, {"verb": "pɹədˈuːs", "noun": "pɹˈoʊduːs"}),
    "resume": Word(_resume, {"verb": "ɹᵻzˈuːm", "noun": "ɹˈɛzuːmˌeɪ"}),
    "polish": Word(_polish, {"verb": "pˈɑːlɪʃ", "Polish": "pˈoʊlɪʃ"}),
    **{w: Word(_adjective_first, {"other": other, "verb": verb}) for w, other, verb in (
        ("perfect", "pˈɜːfɛkt", "pɚfˈɛkt"), ("separate", "sˈɛpɹət", "sˈɛpɚɹˌeɪt"),
        ("moderate", "mˈɑːdɚɹət", "mˈɑːdɚɹˌeɪt"), ("alternate", "ˈɔːltɚnət", "ˈɔːltɚnˌeɪt"),
        ("deliberate", "dᵻlˈɪbɚɹət", "dᵻlˈɪbɚɹˌeɪt"), ("approximate", "ɐpɹˈɑːksɪmət", "ɐpɹˈɑːksɪmˌeɪt"),
        ("elaborate", "ᵻlˈæbɚɹət", "ᵻlˈæbɚɹˌeɪt"), ("articulate", "ɑːɹtˈɪkjʊlət", "ɑːɹtˈɪkjʊlˌeɪt"))},
})

_FIND = re.compile(r"(?<![\w'’/-])(" + "|".join(sorted(WORDS, key=len, reverse=True)) + r")(?![\w/]|['’-]\w)", re.I)
_TOKEN = re.compile(r"\w+n['’]t\b|let['’]s\b|\w+(?:-\w+)*|['’](?:s|re|m|ll|d|ve)\b|[^\w\s'’]", re.I)
_IS = _w("it he she that there what who here where how when everything everyone nothing")


def _tokens(text: str) -> tuple[list[str], list[str], dict[int, int]]:
    raw, words, starts = [], [], {}
    for m in _TOKEN.finditer(text):
        w = m[0].lower().replace("’", "'")
        if w == "'s" and words and words[-1] not in _IS:
            w = "'S"                                                   # Addie's, not it's
        starts[m.start()] = len(words)
        raw.append(m[0])
        words.append(w)
    return raw, words, starts


def readings(text: str) -> list[tuple[int, str, str]]:
    """Every word of ``WORDS`` in ``text``: where it begins, the word, and which reading it has here."""
    found = list(_FIND.finditer(text))
    if not found:
        return []
    out = []
    raw, words, starts = _tokens(text)
    ends = [-1, *(i for i, w in enumerate(words) if w in ".!?…"), len(words)]
    for m in found:
        i = starts.get(m.start())
        if i is None:
            continue
        a = max(e for e in ends if e < i) + 1
        b = min(e for e in ends if e >= i)
        w = m[1].lower()
        out.append((m.start(), w, WORDS[w].which(Place(words[a:b], raw[a:b], i - a))))
    return out


# ─── in what eSpeak wrote ────────────────────────────────────────────────

_PIECE = re.compile(r"([^\s;:,.!?—…\"“”()]+)")
#: What eSpeak also makes of a word, besides the readings above.
_ALSO = {"alternate": ["ɔːltˈɜːnət"], "produce": ["pɹˈɑːduːs"], "graduate": ["ɡɹˈædjuːˌeɪt"], "graduates": ["ɡɹˈædjuːˌeɪts"]}


def _bare(phonemes: str) -> str:
    return re.sub("[ˈˌ]", "", phonemes).removesuffix("ɹ")


_FORMS = {w: frozenset(_bare(x) for x in (*word.said.values(), *_ALSO.get(w, ()))) for w, word in WORDS.items()}


def phonemes(text: str, phonemize: Callable[[str], str]) -> str:
    """``phonemize(text)``, with the words of ``WORDS`` as they are meant here."""
    out = phonemize(text)
    meant = readings(text)
    if not meant:
        return out
    parts = _PIECE.split(out)                         # what is between the pieces, and every second one a piece
    bare = [_bare(x) for x in parts[1::2]]
    about = upto = 0
    for start, word, which in meant:
        like = [i for i, x in enumerate(bare) if x in _FORMS[word]]
        if not like:
            continue                                  # drawn together with its neighbour: it stays as it is
        if len(like) > 1:                             # twice in there, or "red" beside "read"
            if text[upto:start].strip():
                about += len(_PIECE.findall(phonemize(text[upto:start])))
            upto = start
            like.sort(key=lambda i: abs(i - about))
        at, how = 2 * like[0] + 1, WORDS[word].said[which]
        was = parts[at]
        if was.replace("ˌ", "ˈ").removesuffix("ɹ") != how.replace("ˌ", "ˈ"):
            parts[at] = how + ("ɹ" if was.endswith("ɹ") and not how.endswith("ɹ") else "")
    return "".join(parts)


def any_in(text: str) -> bool:
    return _FIND.search(text) is not None
