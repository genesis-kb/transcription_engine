import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.config import settings
from app.transcription import Transcription


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        settings, "TSTBTC_METADATA_DIR", str(tmp_path / "metadata")
    )
    audio = tmp_path / "talk.mp3"
    audio.touch()

    def create(run, raw="Raw text", summary=None):
        engine = Transcription(
            username="tester",
            asr_provider="whisper",
            llm_provider="gemma",
            correct=True,
            summarize=True,
            text_output=True,
            no_db=True,
        )
        engine.max_retries = 1
        engine.metadata_writer.add_timestamp = lambda name: f"{name}_{run}"
        engine.add_transcription_source(str(audio), summary=summary)

        def load_raw(transcript):
            transcript.outputs["raw"] = raw

        def correct(transcript):
            text = transcript.outputs["raw"]
            transcript.outputs["corrected_text"] = f"Corrected {text}"

        def summarize(transcript):
            text = transcript.outputs.get(
                "corrected_text", transcript.outputs["raw"]
            )
            transcript.summary = f"Summary of {text}"

        engine.service.transcribe = load_raw
        engine._load_raw_transcript_from_disk = load_raw
        engine.correction_service.process = Mock(side_effect=correct)
        engine.summary_service.process = Mock(side_effect=summarize)
        return engine

    return create


@pytest.fixture
def failed_export(pipeline):
    first = pipeline(1)
    first.export = Mock(side_effect=OSError("Disk full"))
    failed = first.start()[0]
    assert failed.pipeline_state["failed_stage"] == "export"
    return Path(failed.metadata_file)


def test_resume_restores_text_files(pipeline, failed_export, tmp_path):
    retry = pipeline(2, summary="Source description")
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    assert resumed.pipeline_state["failed_stage"] is None
    assert Path(resumed.metadata_file) != failed_export
    retry.correction_service.process.assert_not_called()
    retry.summary_service.process.assert_not_called()
    saved = json.loads(Path(resumed.metadata_file).read_text())
    for stage in ("correction", "summarization"):
        assert "result" not in saved["pipeline_state"]["stages"][stage]
    folder = tmp_path / "local_models" / "misc"
    assert {f.name: f.read_text() for f in folder.glob("*.txt")} == {
        "talk_raw.txt": "Raw text",
        "talk_corrected.txt": "Corrected Raw text",
        "talk_summary.txt": "Summary of Corrected Raw text",
    }


def test_resume_summarizes_previously_corrected_text(pipeline):
    first = pipeline(1)
    first.summary_service.process.side_effect = TimeoutError()
    assert first.start()[0].pipeline_state["failed_stage"] == "summarization"

    retry = pipeline(2)
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    retry.correction_service.process.assert_not_called()
    assert resumed.summary == "Summary of Corrected Raw text"


@pytest.mark.parametrize("missing_correction", [True, False])
def test_resume_recomputes_missing_outputs(
    pipeline, failed_export, missing_correction
):
    data = json.loads(failed_export.read_text())
    stages = data["pipeline_state"]["stages"]
    if missing_correction:
        stages["correction"] = {"status": "completed"}
    stages["summarization"] = {"status": "completed"}
    failed_export.write_text(json.dumps(data))

    retry = pipeline(2)
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    assert retry.correction_service.process.called == missing_correction
    retry.summary_service.process.assert_called_once()
    assert resumed.summary == "Summary of Corrected Raw text"


def test_resume_discards_outputs_for_changed_text(pipeline, failed_export):
    retry = pipeline(2, raw="Updated text")
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    assert resumed.outputs["corrected_text"] == "Corrected Updated text"
    assert resumed.summary == "Summary of Corrected Updated text"
