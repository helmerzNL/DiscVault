"""Fast entry in the edit form (frontend/js/movie-edit-speed.js).

Two kinds of claim live here, and they need different tests.

The parsing is run, under node, against the real module: "du" has to be Dutch
in an English interface and German in a Dutch one, and a string comparison
cannot notice a case nobody thought of.

The wiring is asserted on the source. Each of these was a measured cost before
this module existed -- a lock button per field in the Tab order, focus left on
"Add audio track" -- and each comes back silently the moment one attribute is
dropped in a refactor, because nothing about a longer Tab order is an error.
"""

import json
import os
import subprocess
import sys
import unittest


BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "movie-edit-speed.js")

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from next_static import NEXT_SCRIPT_ASSETS  # noqa: E402


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


UI = _read(os.path.join(BACKEND_DIR, "next_views_ui.py"))
JS = _read(MODULE_PATH)

ENGLISH = [
    {"code": "en", "names": ["english"]},
    {"code": "nl", "names": ["dutch"]},
    {"code": "de", "names": ["german"]},
    {"code": "da", "names": ["danish"]},
    {"code": "pt-br", "names": ["brazilian portuguese"]},
]
DUTCH = [
    {"code": "en", "names": ["engels", "english"]},
    {"code": "nl", "names": ["nederlands", "dutch"]},
    {"code": "de", "names": ["duits", "german"]},
    {"code": "da", "names": ["deens", "danish"]},
]


def _run(calls):
    """Run [(function, token, languages)] through the real module under node."""
    script = (
        "require(process.argv[1]);"
        "const S = globalThis.DiscVaultMovieEditSpeed;"
        "const calls = JSON.parse(process.argv[2]);"
        "process.stdout.write(JSON.stringify(calls.map(([fn, token, langs]) => S[fn](token, langs))));"
    )
    result = subprocess.run(
        ["node", "-e", script, MODULE_PATH, json.dumps(calls)],
        capture_output=True, text=True, check=True, timeout=60,
    )
    return json.loads(result.stdout)


EVERY_NAME_SCRIPT = r"""
require(process.argv[1]);
const fs = require("fs");
const M = globalThis.DiscVaultMovieEditSpeed;
const codes = eval(/const TRACK_LANGUAGE_VALUES = (\[[\s\S]*?\]);/.exec(fs.readFileSync(process.argv[2], "utf8"))[1]);
const locales = fs.readdirSync(process.argv[3]).map((file) => file.replace(".json", ""));
const bad = [];
let checked = 0;
for (const locale of locales) {
  // The form's own label, and the browser's two styles of the same name.
  const styles = ["dialect", "standard"].map((style) => new Intl.DisplayNames([locale], {type: "language", languageDisplay: style}));
  const label = (code) => {
    const name = styles[0].of(code);
    return name && name.toLowerCase() !== code.toLowerCase() ? name : code;
  };
  const languages = M.buildLanguages(codes, label, locale);
  const typed = (language) => [language.label].concat(styles.map((style) => style.of(language.code)));
  for (const language of languages) {
    // Two tags can share a name (zh and cmn are both "Chinese"); either is right
    // for the bare name, only the tag itself is right once it is written out.
    const same = languages
      .filter((other) => other.names.some((name) => M.nameKey(name) === M.nameKey(language.label)))
      .map((other) => other.code).concat([language.code]);
    const cases = [
      [language.label + " (" + language.code + ")", [language.code]],
      [language.code, [language.code]],
    ];
    for (const text of typed(language)) {
      const shared = languages
        .filter((other) => other.names.some((name) => M.nameKey(name) === M.nameKey(text)))
        .map((other) => other.code).concat([language.code]);
      cases.push([text, shared]);
    }
    for (const [text, accepted] of cases) {
      checked += 1;
      const tokens = M.splitTokens(text, languages);
      const got = tokens.length === 1 ? M.parseSubtitle(tokens[0], languages) : null;
      if (!got || !accepted.includes(got.languageCode)) bad.push([locale, text, got && got.languageCode]);
    }
    checked += 1;
    const audio = M.parseAudioTrack(language.label + " DTS-HD MA 5.1", languages);
    if (!audio || !same.includes(audio.languageCode) || audio.codec !== "dts_hd_ma" || audio.channels !== "5.1") {
      bad.push([locale, language.label + " DTS-HD MA 5.1", audio && audio.languageCode]);
    }
  }
}
process.stdout.write(JSON.stringify({checked, locales: locales.length, codes: codes.length, bad: bad.slice(0, 20)}));
"""


class EveryLanguageNameTests(unittest.TestCase):
    """Whatever the form offers as a language can be typed back.

    "Chinees (vereenvoudigd)" was picked from the suggestions and refused: the
    brackets were stripped from what was typed and not from the name it was
    compared with. Hand-written fixtures cannot find the next one of those, so
    this runs every language the form lists, under its name in every interface
    language, through the real parser.
    """

    def test_every_name_in_every_interface_language_is_recognised(self):
        done = subprocess.run(
            ["node", "-e", EVERY_NAME_SCRIPT, MODULE_PATH,
             os.path.join(BACKEND_DIR, "next_views_ui.py"),
             os.path.join(APP_DIR, "frontend", "i18n", "next")],
            capture_output=True, text=True, check=True, timeout=120,
        )
        result = json.loads(done.stdout)
        self.assertEqual(result["bad"], [])
        self.assertGreaterEqual(result["locales"], 29)
        self.assertGreater(result["codes"], 90)
        self.assertGreater(result["checked"], 10000)

    def test_names_with_punctuation_and_a_written_out_code(self):
        dutch = [
            {"code": "zh", "names": ["chinees", "chinese"]},
            {"code": "cmn", "names": ["chinees", "chinese"]},
            {"code": "zh-hans", "names": ["chinees (vereenvoudigd)", "chinese (simplified)"]},
            {"code": "en", "names": ["engels", "english"]},
            {"code": "nl", "names": ["nederlands", "dutch"]},
        ]
        got = _run([
            ["parseSubtitle", "Chinees (vereenvoudigd)", dutch],
            ["parseSubtitle", "chinees vereenvoudigd sdh", dutch],
            ["parseSubtitle", "Chinees (cmn)", dutch],
            ["parseSubtitle", "zh hans", dutch],
            ["parseAudioTrack", "Chinees (vereenvoudigd) DTS-HD MA 5.1", dutch],
            # A second language word is not a correction of the first.
            ["parseAudioTrack", "English nl dd 2.0", dutch],
        ])
        self.assertEqual(got[0], {"languageCode": "zh-hans", "subtitleType": "full"})
        self.assertEqual(got[1], {"languageCode": "zh-hans", "subtitleType": "sdh"})
        self.assertEqual(got[2], {"languageCode": "cmn", "subtitleType": "full"})
        self.assertEqual(got[3], {"languageCode": "zh-hans", "subtitleType": "full"})
        self.assertEqual(got[4]["languageCode"], "zh-hans")
        self.assertEqual(got[4]["codec"], "dts_hd_ma")
        self.assertEqual(got[5]["languageCode"], "en")


class QuickEntryParsingTests(unittest.TestCase):
    def test_subtitles(self):
        got = _run([
            ["parseSubtitle", "du", ENGLISH],
            ["parseSubtitle", "du", DUTCH],
            ["parseSubtitle", "en sdh", ENGLISH],
            ["parseSubtitle", "Brazilian Portuguese", ENGLISH],
            ["parseSubtitle", "German (forced)", ENGLISH],
            ["parseSubtitle", "klingon", ENGLISH],
            # A word left over is not a language: guessing would store a
            # subtitle the user never typed.
            ["parseSubtitle", "nl something", ENGLISH],
        ])
        self.assertEqual(got[0], {"languageCode": "nl", "subtitleType": "full"})
        # The prefix is read in the interface language first.
        self.assertEqual(got[1], {"languageCode": "de", "subtitleType": "full"})
        self.assertEqual(got[2], {"languageCode": "en", "subtitleType": "sdh"})
        self.assertEqual(got[3], {"languageCode": "pt-br", "subtitleType": "full"})
        self.assertEqual(got[4], {"languageCode": "de", "subtitleType": "forced"})
        self.assertIsNone(got[5])
        self.assertIsNone(got[6])

    def test_audio_tracks(self):
        got = _run([
            ["parseAudioTrack", "en dts-hd ma 5.1", ENGLISH],
            ["parseAudioTrack", "English Dolby Atmos TrueHD 7.1", ENGLISH],
            ["parseAudioTrack", "nl dd 5.1", ENGLISH],
            ["parseAudioTrack", "german DD+ 7.1 atmos", ENGLISH],
            ["parseAudioTrack", "de dts:x", ENGLISH],
            ["parseAudioTrack", "en dts 5.1", ENGLISH],
            ["parseAudioTrack", "da stereo pcm", ENGLISH],
            ["parseAudioTrack", "en", ENGLISH],
            ["parseAudioTrack", "dts 5.1", ENGLISH],
        ])
        track = lambda language, codec, channels, immersive: {  # noqa: E731
            "languageCode": language, "codec": codec, "channels": channels, "immersiveFormat": immersive,
        }
        self.assertEqual(got[0], track("en", "dts_hd_ma", "5.1", None))
        self.assertEqual(got[1], track("en", "dolby_truehd", "7.1", "dolby_atmos"))
        self.assertEqual(got[2], track("nl", "dolby_digital", "5.1", None))
        self.assertEqual(got[3], track("de", "dolby_digital_plus", "7.1", "dolby_atmos"))
        # DTS:X is carried by a DTS-HD Master Audio stream, never by plain DTS.
        self.assertEqual(got[4], track("de", "dts_hd_ma", None, "dts_x"))
        self.assertEqual(got[5], track("en", "dts", "5.1", None))
        self.assertEqual(got[6], track("da", "pcm", "2.0", None))
        # A language alone is a track; the form saves a codec-less row too.
        self.assertEqual(got[7], track("en", None, None, None))
        # No language, no track.
        self.assertIsNone(got[8])

    def test_tokens_split_on_commas_and_semicolons(self):
        script = (
            "require(process.argv[1]);"
            "process.stdout.write(JSON.stringify(globalThis.DiscVaultMovieEditSpeed.splitTokens('en, nl sdh;  fr ,,')));"
        )
        out = subprocess.run(["node", "-e", script, MODULE_PATH], capture_output=True, text=True, check=True, timeout=60)
        self.assertEqual(json.loads(out.stdout), ["en", "nl sdh", "fr"])


class EditFormWiringTests(unittest.TestCase):
    def test_module_is_served_loaded_and_precached(self):
        self.assertIn("movie-edit-speed.js", NEXT_SCRIPT_ASSETS)
        self.assertIn('<script src="/api/next/app/js/movie-edit-speed.js" defer></script>', UI)
        sw = _read(os.path.join(APP_DIR, "frontend", "service-worker.js"))
        self.assertIn('"/api/next/app/js/movie-edit-speed.js"', sw)

    def test_lock_duplicate_and_remove_buttons_are_not_tab_stops(self):
        self.assertIn('btn.className = "movie-edit-lock";', UI)
        lock = UI.index('btn.className = "movie-edit-lock";')
        self.assertIn("btn.tabIndex = -1;", UI[lock:lock + 400])
        self.assertIn('class="movie-edit-track-duplicate" tabindex="-1"', UI)
        self.assertEqual(UI.count('class="movie-edit-track-remove" tabindex="-1"'), 2)
        self.assertIn('class="movie-edit-track-remove movie-edit-disc-remove" tabindex="-1"', UI)
        # ...and each keeps a keyboard route, or taking it out of the Tab order
        # would have taken it away from the keyboard altogether.
        for route in ('event.code === "KeyL"', 'event.key === "Delete"', 'event.key === "d"'):
            self.assertIn(route, JS)

    def test_the_duplicate_button_does_not_share_the_remove_class(self):
        # The form removes a row on any click inside `.movie-edit-track-remove`.
        self.assertNotIn("movie-edit-track-remove movie-edit-track-duplicate", UI)

    def test_every_track_editor_has_a_quick_entry_field(self):
        # Twice in the static release-level editors, twice in the disc row.
        self.assertEqual(UI.count('data-track-quick="audioTracks"'), 1)
        self.assertEqual(UI.count('data-track-quick="subtitles"'), 1)
        self.assertEqual(UI.count('${trackQuickAddHtml("audioTracks")}'), 1)
        self.assertEqual(UI.count('${trackQuickAddHtml("subtitles")}'), 1)

    def test_enter_in_a_quick_field_never_submits_the_form(self):
        quick = JS.index('target.classList.contains("movie-edit-track-quick")')
        block = JS[quick:quick + 400]
        self.assertLess(block.index("event.preventDefault();"), block.index("quickAdd(target)"))

    def test_language_list_is_not_the_old_shortlist(self):
        start = UI.index("const TRACK_LANGUAGE_VALUES = [")
        values = UI[start:UI.index("];", start)]
        for code in ('"en"', '"nl"', '"pt-br"', '"yue"', '"vi"', '"hr"', '"bg"'):
            self.assertIn(code, values)
        # The common ones stay in front: type-ahead lands on the first match.
        self.assertLess(values.index('"da"'), values.index('"af"'))

    def test_one_page_mode_follows_the_series_tab(self):
        self.assertIn('id="movieEditOnePageToggle"', UI)
        self.assertIn(
            ".movie-edit-layout.movie-edit-one-page:has(#movieEditTabSeries.hidden) #movieEditSectionSeries", UI
        )

    def test_copied_discs_carry_no_identity(self):
        start = UI.index("async function copyMovieEditSpecsFrom(movieId)")
        body = UI[start:start + 2600]
        for dropped in ("delete copy.id;", "delete copy.seasonIds;", "delete copy.episodeIds;"):
            self.assertIn(dropped, body)


if __name__ == "__main__":
    unittest.main()
