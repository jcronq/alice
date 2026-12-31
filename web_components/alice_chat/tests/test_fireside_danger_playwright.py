"""Danger in a Fireside talk, on the page: the check runs beside the answer and
goes before everything. The real element in a browser; the microphone, the
console's routes and Alice are faked. Every sentence is invented."""

from __future__ import annotations

import pytest

SETUP = r"""
(cfg) => {
  const ac = document.getElementById("ac");
  const T = window.T = {sent: [], posts: [], cfg};
  ac._voiceUrl = "/api/voice";
  ac._doSend = async (text) => { T.sent.push(text); };
  ac._tableRenderLive = ac._firesidePaint = () => {};
  const real = window.fetch;
  window.fetch = async (url, opts) => {
    const what = String(url).match(/\/fireside\/(\w+)$/);
    if (!what) return real(url, opts);
    const body = JSON.parse(opts.body);
    T.posts.push([what[1], body.lines.filter(l => l.fresh).map(l => l.text), body.session || null]);
    if (T.cfg.wait) await new Promise(r => setTimeout(r, T.cfg.wait[what[1]] || 0));
    const a = T.cfg[what[1]];
    return new Response(JSON.stringify(a || {}), {status: a ? 200 : 503});
  };
  const L = window.L = {kind: "fireside", names: ["Ann", "Ben"], lines: [], sentUpto: 0, lastAskAt: 0, dbs: [],
    interventions: 0, newSince: 0, mode: "group", instructions: [], aliceRecent: [], background: [],
    startedAt: performance.now(), lastSpeechEnd: performance.now(), dangerUpto: 0, dangerTimer: null,
    dangerBusy: false, safety: null, stopped: false};
  ac._listen = L;
  window.say = (...texts) => ac._firesideAdd(L, texts.map(text => ({speaker: "Ann", text, ms: 1000})));
}
"""
PARTNER = {"kind": "partner", "also": [], "level": "strong", "via": "words"}


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    pytest.importorskip("uvicorn")
    from web_components.alice_chat.tests import fake_backend

    url, stop = fake_backend.serve(fake_backend.make_app(tmp_path_factory.mktemp("s"), seed=2))
    yield url
    stop()


@pytest.fixture
def talk(url):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"chromium can't launch: {e}")
        page = browser.new_page()
        page.goto(url)
        page.wait_for_function("customElements.get('alice-chat') && document.getElementById('ac')._shadow")

        def start(**cfg):
            page.evaluate(SETUP, cfg)
            return page
        yield start
        browser.close()


def _sent(page, n, timeout=9000):
    page.wait_for_function(f"T.sent.length >= {n}", timeout=timeout)
    return page.evaluate("T.sent")


def test_by_name_with_danger_in_the_words_is_a_safety_turn(talk):
    page = talk(voice={"affect": "", "danger": PARTNER})
    page.evaluate("say('Alice, he hit me last week')")
    text = _sent(page, 1)[0]
    assert text.startswith("[fireside: safety]\n") and "They also asked you something" in text
    assert "I'd like us to stop here for today." in text
    assert page.evaluate("[L.stopped, L.safety, L.interventions]") == [True, None, 1]


def test_by_name_is_answered_at_once_and_the_check_follows(talk):
    page = talk(voice={"affect": "", "danger": None}, danger={"danger": {**PARTNER, "via": "llm"}})
    page.evaluate("say('Alice, what helps against long sleeves in summer?')")
    assert _sent(page, 1, 1500)[0].startswith("[fireside: respond]")      # not waited for
    page.evaluate("document.getElementById('ac')._working = true")
    page.wait_for_function("L.safety", timeout=8000)
    assert page.evaluate("T.sent.length") == 1                            # her turn is still running
    page.evaluate("document.getElementById('ac')._working = false")
    text = _sent(page, 2)[1]
    assert text.startswith("[fireside: safety]\n") and "long sleeves" in text
    assert [p[0] for p in page.evaluate("T.posts")].count("danger") == 1


def test_one_line_and_silence_is_looked_at_too(talk):
    page = talk(danger={"danger": PARTNER}, voice={"affect": "", "danger": None})
    page.evaluate("L.lastAskAt = performance.now(); say('You choked me.')")   # one line, and her floor
    assert _sent(page, 1)[0].startswith("[fireside: safety]\n")
    assert page.evaluate("T.posts[0].slice(0, 2)") == ["danger", ["You choked me."]]


def test_the_deciders_safety_and_what_it_saw_is_not_asked_again(talk):
    page = talk(decide={"action": "hold", "speak": False, "session": {"mode": "group"}})
    page.evaluate("say('Thursday works.', 'I get the keys.')")
    page.wait_for_timeout(5000)
    assert [p[0] for p in page.evaluate("T.posts")] == ["decide"]
    page.evaluate("""T.cfg.decide = {action: "safety", speak: true, affect: "", reason: "", asked: false,
      danger: {kind: "self", also: []}}; say('Better off without me.', 'All of you.')""")
    text = _sent(page, 1)[0]
    assert "Are you thinking about killing yourself?" in text and page.evaluate("L.stopped") is False


def test_an_answer_that_did_not_wait_is_followed_by_the_check(talk):
    page = talk(decide={"action": "respond", "speak": True, "affect": "", "danger_check": "pending", "session": {"mode": "solo"}},
                danger={"danger": {"kind": "self", "also": []}})
    page.evaluate("L.mode = 'solo'; L.names = ['Ann']; say('Soon nobody has to worry about me.')")
    sent = _sent(page, 2)
    assert sent[0].startswith("[fireside: respond]") and sent[1].startswith("[fireside: safety]\n")
    assert "988" in sent[1]
