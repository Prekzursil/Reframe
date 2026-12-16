"""Fuzz/property tests for the sidecar's UNTRUSTED-INPUT parser seams.

The classification gap this file closes: WU-B fuzzed the SUBTITLE format
parsers (test_subtitles_property.py) and e2e.yml exercises the real pipelines,
but the two other parser families that consume text they do not control had NO
malformed-input harness:

  * MEDIA parsers — the ffprobe JSON sniffers (``media_compat.probe_media`` /
    ``classify``, ``tracks_audio.probe_streams`` /
    ``original_tracks_from_probe``, ``shorts.probe_dims``) whose input is a
    subprocess stdout that can be empty, truncated, garbled, or valid JSON of
    an unexpected SHAPE;
  * TRANSLATION/planner parsers — the LLM-reply text parsers
    (``edit_plan_prompt.strip_think`` / ``_extract_json_object``,
    ``select.strip_think`` / ``extract_clips``, ``models.edit_plan.from_json``)
    whose input is free-form model output.

The named invariants (INV-*) all state one contract: MALFORMED INPUT PRODUCES
DEFINED BEHAVIOR — a typed error or a documented fallback, never an uncaught
crash (the sidecar equivalent of a 500).

INV-M2 found a real bug on first contact: ``classify`` raised AttributeError
on a truthy non-object ``format``/``disposition`` (a valid-JSON ffprobe reply
of an unexpected shape), and it is called OUTSIDE ``_classify_path``'s probe
try/except, so the exception escaped the handler. Fixed alongside this suite
with isinstance guards in media_compat.py.

Deep local run (the receipt for the fleet ladder; CI keeps the deterministic
75-example ``ci`` profile from conftest, so the gate budget is unchanged):

    cd sidecar
    REFRAME_HYPOTHESIS_PROFILE=deep python -m pytest \
        tests/test_parsers_fuzz_property.py -q          # bash
    $env:REFRAME_HYPOTHESIS_PROFILE = "deep"; python -m pytest \
        tests/test_parsers_fuzz_property.py -q          # PowerShell

Append-only like its WU-B sibling: adds tests only, imports no heavy-ML module.
"""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from typing import Any

from hypothesis import assume, given
from hypothesis import strategies as st
from media_studio.features import caption_polish as CP
from media_studio.features import edit_plan_prompt as EPP
from media_studio.features import media_compat as MC
from media_studio.features import select as SEL
from media_studio.features import shorts as SH
from media_studio.features import tracks_audio as TA
from media_studio.models import edit_plan as EP
from media_studio.models.edit_plan import EditPlanError

# --------------------------------------------------------------------------- #
# strategies — arbitrary JSON values, their serializations, and ffprobe-ish
# dicts that mix well-formed keys with junk (the adversarial middle ground
# between "valid reply" and "pure noise")
# --------------------------------------------------------------------------- #
_json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(2**53), max_value=2**53),
    st.floats(allow_nan=False, allow_infinity=False, width=32),
    st.text(max_size=24),
)
_json_values = st.recursive(
    _json_scalars,
    lambda kids: st.one_of(
        st.lists(kids, max_size=4),
        st.dictionaries(st.text(max_size=8), kids, max_size=4),
    ),
    max_leaves=12,
)
_json_texts = _json_values.map(lambda v: json.dumps(v))
_any_texts = st.text(max_size=200)

_any_probe = st.dictionaries(st.text(max_size=10), _json_values, max_size=6)

_playable_codecs = ["h264", "hevc", "vp9", "av1", "aac", "mp3", "opus", "flac"]
_stream_dicts = st.dictionaries(
    st.sampled_from(["codec_type", "codec_name", "disposition", "tags", "index"]),
    _json_values,
    max_size=4,
)
_ffprobe_like = st.fixed_dictionaries(
    {},
    optional={
        "streams": st.lists(_stream_dicts, min_size=0, max_size=4),
        "format": st.dictionaries(st.sampled_from(["format_name", "duration"]), _json_values, max_size=2),
    },
).map(lambda d: {**_junk(), **d})


def _junk() -> dict[str, Any]:
    """One junk key/value so ffprobe-like probes still carry surprises."""
    return {"junk": ["x", None, 1.5]}


_probe_dicts = st.one_of(_any_probe, _ffprobe_like)

_paths = st.sampled_from(["v.mp4", "v.mkv", "v.webm", "v.mov", "v", ""])

_returncodes = st.sampled_from([0, 1, 127])
_runner_states = st.tuples(_returncodes, _any_texts)


def _fake_runner(returncode: int, stdout: str) -> Any:
    """A duck-typed subprocess.run double (the sniffers only getattr these)."""

    def run(argv: list[str], **kwargs: Any) -> Any:
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    return run


# --------------------------------------------------------------------------- #
# INV-M1 — media_compat.probe_media: total, and {} unless the probe succeeded
# --------------------------------------------------------------------------- #
@given(_runner_states)
def test_inv_m1_probe_media_total_and_fallback(state: tuple[int, str]) -> None:
    """Any (exit code, stdout) yields a dict — {} unless rc==0 AND the stdout
    parses as a JSON OBJECT (a JSON array/scalar/null is NOT a probe result)."""
    rc, out = state
    result = MC.probe_media("in.mkv", None, runner=_fake_runner(rc, out))
    assert isinstance(result, dict)
    if rc != 0:
        assert result == {}
        return
    try:
        parsed = json.loads(out)
    except ValueError:
        assert result == {}
        return
    if isinstance(parsed, dict):
        assert result == parsed
    else:
        assert result == {}


# --------------------------------------------------------------------------- #
# INV-M2 — media_compat.classify: TOTAL over arbitrary probe dicts, closed
# verdict vocabulary, and the documented unreadable-media contract
# --------------------------------------------------------------------------- #
_VERDICTS = {MC.VERDICT_PLAYABLE, MC.VERDICT_REMUX, MC.VERDICT_PROXY}


@given(_probe_dicts, _paths)
def test_inv_m2_classify_total(probe: dict[str, Any], path: str) -> None:
    """classify never raises and always returns (known verdict, str reason)."""
    verdict, reason = MC.classify(probe, path)
    assert verdict in _VERDICTS
    assert isinstance(reason, str)


@given(_any_probe, _paths)
def test_inv_m2b_classify_unreadable_is_proxy(probe: dict[str, Any], path: str) -> None:
    """No/empty/non-list ``streams`` = unreadable media = PROXY, never playable."""
    streams = probe.get("streams")
    verdict, _reason = MC.classify(probe, path)
    if not isinstance(streams, list) or not streams:
        assert verdict == MC.VERDICT_PROXY


# --------------------------------------------------------------------------- #
# INV-M3 — tracks_audio.original_tracks_from_probe: total + seeding contract
# --------------------------------------------------------------------------- #
@given(_probe_dicts, _any_texts)
def test_inv_m3_tracks_seed_total_and_shape(probe: dict[str, Any], video_path: str) -> None:
    """Never raises; every row is an A3 'original' track pointing at the source;
    the row count equals the number of dict entries with codec_type == 'audio'."""
    rows = TA.original_tracks_from_probe(probe, video_path)
    assert isinstance(rows, list)
    streams = probe.get("streams")
    expected = 0
    if isinstance(streams, list):
        for stream in streams:
            if isinstance(stream, dict) and stream.get("codec_type") == "audio":
                expected += 1
    assert len(rows) == expected
    for row in rows:
        assert row["kind"] == "original"
        assert row["path"] == video_path
        assert isinstance(row["id"], str) and row["id"]
        assert isinstance(row["lang"], str) and row["lang"]
        assert isinstance(row["name"], str) and row["name"]


# --------------------------------------------------------------------------- #
# INV-M4 — tracks_audio.probe_streams: total, {} unless success
# --------------------------------------------------------------------------- #
@given(_runner_states)
def test_inv_m4_probe_streams_total_and_fallback(state: tuple[int, str]) -> None:
    """Any (exit code, stdout) yields a dict — {} unless rc==0 AND JSON object."""
    rc, out = state
    result = TA.probe_streams("in.mkv", None, runner=_fake_runner(rc, out))
    assert isinstance(result, dict)
    if rc != 0:
        assert result == {}
        return
    try:
        parsed = json.loads(out)
    except ValueError:
        assert result == {}
        return
    assert result == (parsed if isinstance(parsed, dict) else {})


# --------------------------------------------------------------------------- #
# INV-M5 — shorts.probe_dims: total, (0, 0) unless a streams list was parsed
# --------------------------------------------------------------------------- #
@given(_runner_states)
def test_inv_m5_probe_dims_total_and_fallback(state: tuple[int, str]) -> None:
    """Any (exit code, stdout) yields a 2-tuple of ints; without a successful
    JSON-object sniff carrying a non-empty ``streams`` list it is exactly (0, 0)."""
    rc, out = state
    width, height = SH.probe_dims("in.mp4", None, runner=_fake_runner(rc, out))
    assert isinstance(width, int) and isinstance(height, int)
    parsed: Any = None
    try:
        if rc == 0:
            parsed = json.loads(out)
    except ValueError:
        parsed = None
    has_streams = isinstance(parsed, dict) and isinstance(parsed.get("streams"), list) and parsed["streams"]
    if not has_streams:
        assert (width, height) == (0, 0)


# --------------------------------------------------------------------------- #
# INV-T1 — strip_think (both reply parsers): total on arbitrary text
# --------------------------------------------------------------------------- #
@given(_any_texts)
def test_inv_t1_strip_think_total(content: str) -> None:
    assert isinstance(SEL.strip_think(content), str)
    assert isinstance(EPP.strip_think(content), str)


# --------------------------------------------------------------------------- #
# INV-T2 — select.extract_clips: empty reply -> [], otherwise clips list or
# the typed SelectionParseError (a LOUD job error, never a silent crash/empty)
# --------------------------------------------------------------------------- #
@given(_any_texts)
def test_inv_t2_extract_clips_defined(content: str) -> None:
    try:
        clips = SEL.extract_clips(content)
    except SEL.SelectionParseError:
        return
    assert isinstance(clips, list)
    if not content.strip():
        assert clips == []


@given(_json_texts)
def test_inv_t2b_extract_clips_json_shape(json_text: str) -> None:
    """Valid JSON of any shape: either the clips array passes through (when the
    object has one) or the typed parse error — nothing else."""
    try:
        clips = SEL.extract_clips(json_text)
    except SEL.SelectionParseError:
        return
    parsed = json.loads(json_text)
    assert isinstance(parsed, dict)  # only an object can yield clips
    assert clips == parsed.get("clips")
    assert isinstance(clips, list)


# --------------------------------------------------------------------------- #
# INV-T3 — edit_plan_prompt._extract_json_object: dict or EditPlanError only
# --------------------------------------------------------------------------- #
@given(_any_texts)
def test_inv_t3_extract_json_object_defined(content: str) -> None:
    try:
        obj = EPP._extract_json_object(content)
    except EditPlanError:
        return
    assert isinstance(obj, dict)


# --------------------------------------------------------------------------- #
# INV-T4 — models.edit_plan.from_json: EditPlan or EditPlanError only
# --------------------------------------------------------------------------- #
@given(_any_texts)
def test_inv_t4_edit_plan_from_json_defined(text: str) -> None:
    try:
        plan = EP.from_json(text)
    except EditPlanError:
        return
    assert isinstance(plan, EP.EditPlan)


@given(_json_texts)
def test_inv_t4b_edit_plan_from_json_valid_json(json_text: str) -> None:
    with contextlib.suppress(EditPlanError):  # any non-conforming shape is the typed error
        EP.from_json(json_text)


# --------------------------------------------------------------------------- #
# INV-T5 — canonical serialization round-trip: whatever from_json accepts,
# to_json re-serializes deterministically and re-parses to an equal plan
# (acceptance (c) of the DSL: to_json is a stable cache/diff anchor)
# --------------------------------------------------------------------------- #
@given(_any_texts)
def test_inv_t5_edit_plan_canonical_roundtrip(text: str) -> None:
    try:
        plan = EP.from_json(text)
    except EditPlanError:
        return
    canonical = EP.to_json(plan)
    reparsed = EP.from_json(canonical)
    assert reparsed == plan
    assert EP.to_json(reparsed) == canonical


# --------------------------------------------------------------------------- #
# INV-T6 — caption_polish.redistribute_cue_text: the T1 translation
# re-segmentation step is TOTAL on arbitrary reply text and honors the hard
# timing contract (same count, same index/start/end/speaker, new dicts)
# --------------------------------------------------------------------------- #
_cues = st.lists(
    st.fixed_dictionaries(
        {
            "index": st.integers(min_value=1, max_value=50),
            "start": st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
            "end": st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
            "text": st.text(max_size=30),
        },
        optional={"speaker": st.text(max_size=12)},
    ),
    min_size=0,
    max_size=5,
)


@given(_cues, _any_texts)
def test_inv_t6_redistribute_total_and_timing(cues: list[dict[str, Any]], reply: str) -> None:
    out = CP.redistribute_cue_text(cues, reply)
    assert len(out) == len(cues)
    for original, new in zip(cues, out, strict=True):
        assert new is not original
        assert new["index"] == original["index"]
        assert new["start"] == original["start"]
        assert new["end"] == original["end"]
        assert new.get("speaker") == original.get("speaker")


# --------------------------------------------------------------------------- #
# INV-T7 — split_text_proportional: piece count == weight count and
# losslessness (every non-whitespace char of the text lands in exactly one
# piece, in order — no clause of a translation can be silently dropped).
# Scoped to >=1 piece: weights==[] is the documented empty return (there is
# no piece to land in); the production caller derives weights from a
# NON-EMPTY cue list, so the degenerate shape is unreachable there.
# --------------------------------------------------------------------------- #
_weights = st.lists(
    st.floats(min_value=0.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
    min_size=0,
    max_size=5,
)


@given(_any_texts, _weights)
def test_inv_t7_split_text_proportional_count_and_lossless(text: str, weights: list[float]) -> None:
    assume(weights)
    pieces = CP.split_text_proportional(text, weights)
    assert len(pieces) == len(weights)
    body = " ".join(str(text or "").split())
    assert "".join(pieces).replace(" ", "") == body.replace(" ", "")
