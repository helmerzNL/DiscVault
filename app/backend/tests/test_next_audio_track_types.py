"""Audio track types and the wider codec vocabulary (sync-contract 4.7)."""

from __future__ import annotations

import unittest

from app.backend.next_metadata import keep_audio_track_types, normalize_audio_tracks
from app.backend.next_movievault_v2_field_corrections import _audio_tracks
from app.backend.next_plugins._collection_import_base import clz_audio_track


def _track(**values):
    return {"languageCode": "en", "codec": "dolby_digital", "channels": "2.0", "immersiveFormat": None, **values}


class AudioTrackTypeTests(unittest.TestCase):
    def test_a_stated_type_is_kept_and_an_absent_one_is_not_invented(self):
        assert normalize_audio_tracks([_track(audio_track_type="commentary")])[0]["audioTrackType"] == "commentary"
        assert "audioTrackType" not in normalize_audio_tracks([_track()])[0]


    def test_two_tracks_that_differ_only_by_type_stay_two(self):
        assert len(normalize_audio_tracks([_track(), _track(audioTrackType="commentary")])) == 2


    def test_an_older_client_keeps_the_stored_type(self):
        stored = [_track(), _track(audioTrackType="commentary")]
        kept = keep_audio_track_types([_track(), _track()], stored)
        assert [track.get("audioTrackType") for track in kept] == ["commentary", None]


    def test_a_client_that_states_the_type_is_taken_at_its_word(self):
        stored = [_track(audioTrackType="commentary")]
        assert keep_audio_track_types([_track(audioTrackType="full")], stored)[0]["audioTrackType"] == "full"
        both = keep_audio_track_types([_track(), _track(audioTrackType="commentary")], stored)
        assert [track.get("audioTrackType") for track in both] == [None, "commentary"]


    def test_a_typed_track_is_left_out_of_a_correction_and_does_not_block_it(self):
        commentary = {"languageCode": "en", "codec": "", "audioTrackType": "commentary"}
        sent = _audio_tracks([_track(codec="dts_es", channels="6.1"), commentary])
        assert [(track["codec"], track["channels"]) for track in sent] == [("dts_es", "6.1")]
        assert _audio_tracks([commentary]) is None


    def test_clz_labels_are_read(self):
        def read(name):
            track = clz_audio_track(name)
            assert isinstance(track, dict), name
            return track["codec"], track["channels"], track["immersiveFormat"], track.get("audioTrackType")

        assert read("Commentary [English]") == ("", None, None, "commentary")
        assert read("Descriptive Audio 5.1 [English]") == ("", "5.1", None, "audio_description")
        assert read("Dolby Digital 5.1 EX [English]") == ("dolby_digital_ex", "5.1", None, None)
        assert read("Dolby Digital Surround [English]") == ("dolby_surround", None, None, None)
        assert read("DTS 5.1 ES [English]") == ("dts_es", "5.1", None, None)
        assert read("Dolby Digital 4.0 [English]") == ("dolby_digital", "4.0", None, None)
        assert read("DTS Headphone: X [English]") == ("", None, "dts_headphone_x", None)
