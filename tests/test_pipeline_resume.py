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

    def create(run, *, correct=True, summarize=True, summary=None):
        engine = Transcription(
            username="tester",
            asr_provider="whisper",
            llm_provider="gemma",
            correct=correct,
            summarize=summarize,
            text_output=True,
            no_db=True,
        )
        engine.max_retries = 1
        engine.metadata_writer.add_timestamp = lambda name: f"{name}_{run}"
        engine.add_transcription_source(str(audio), summary=summary)

        def transcribe(transcript):
            output = engine.metadata_writer.write_json(
                data={"text": "Raw text", "segments": []},
                file_path=transcript.output_path_with_title,
                filename="whisperservice",
            )
            transcript.outputs["transcription_service_output_file"] = output
            engine.service.finalize_transcript(transcript)

        def correct_text(transcript):
            text = transcript.outputs["raw"]
            transcript.outputs["corrected_text"] = f"Corrected {text}"

        def summarize_text(transcript):
            text = transcript.outputs.get(
                "corrected_text", transcript.outputs["raw"]
            )
            transcript.summary = f"Summary of {text}"

        engine.service.transcribe = Mock(side_effect=transcribe)
        if correct:
            engine.correction_service.process = Mock(side_effect=correct_text)
        if summarize:
            engine.summary_service.process = Mock(side_effect=summarize_text)
        return engine

    return create


@pytest.fixture
def failed_export(pipeline):
    first = pipeline(1)
    first.export = Mock(side_effect=OSError("Disk full"))
    failed = first.start()[0]
    assert failed.pipeline_state["failed_stage"] == "export"
    return failed


@pytest.mark.parametrize("correct", [True, False])
@pytest.mark.parametrize("summarize", [True, False])
@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (None, "Summary of Corrected Raw text"),
        ("Supplied on retry", "Supplied on retry"),
    ],
)
def test_resume_restores_text_files(
    pipeline, failed_export, tmp_path, correct, summarize, summary, expected
):
    retry = pipeline(2, correct=correct, summarize=summarize, summary=summary)
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    assert resumed.summary == expected
    assert resumed.pipeline_state["failed_stage"] is None
    assert resumed.metadata_file != failed_export.metadata_file
    retry.service.transcribe.assert_not_called()
    if correct:
        retry.correction_service.process.assert_not_called()
    if summarize:
        retry.summary_service.process.assert_not_called()
    saved = json.loads(Path(resumed.metadata_file).read_text())
    for stage in ("correction", "summarization"):
        assert "result" not in saved["pipeline_state"]["stages"][stage]
    folder = tmp_path / "local_models" / "misc"
    assert {f.name: f.read_text() for f in folder.glob("*.txt")} == {
        "talk_raw.txt": "Raw text",
        "talk_corrected.txt": "Corrected Raw text",
        "talk_summary.txt": expected,
    }


def test_resume_keeps_supplied_summary_after_retranscription(
    pipeline, failed_export
):
    Path(failed_export.outputs["transcription_service_output_file"]).unlink()
    retry = pipeline(2, summary="Supplied on retry")

    def transcribe(transcript):
        transcript.outputs["raw"] = "Raw text"
        transcript.summary = "Provider summary"

    retry.service.transcribe.side_effect = transcribe
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    retry.service.transcribe.assert_called_once()
    retry.summary_service.process.assert_not_called()
    assert resumed.summary == "Supplied on retry"


@pytest.mark.parametrize("status", ["completed", "failed", "skipped"])
def test_resume_checkpoints_supplied_summary(pipeline, tmp_path, status):
    first = pipeline(1, summarize=status != "skipped")
    if status == "failed":
        first.summary_service.process.side_effect = TimeoutError()
    first.export = Mock(side_effect=OSError("Disk full"))
    failed = first.start()[0]
    assert failed.pipeline_state["stages"]["summarization"]["status"] == status

    retry = pipeline(2, summary="Supplied on retry")
    retry.export = Mock(side_effect=OSError("Disk full"))
    failed_again = retry.start()[0]
    assert failed_again.pipeline_state["failed_stage"] == "export"
    retry.summary_service.process.assert_not_called()
    assert failed_again.summary == "Supplied on retry"

    final = pipeline(3)
    resumed = final.start()[0]

    assert resumed.status == "completed"
    final.summary_service.process.assert_not_called()
    assert resumed.summary == "Supplied on retry"
    output = tmp_path / "local_models" / "misc" / "talk_summary.txt"
    assert output.read_text() == "Supplied on retry"


def test_fresh_run_generates_summary_when_enabled(pipeline):
    first = pipeline(1, summary="Source description")
    completed = first.start()[0]

    assert completed.status == "completed"
    first.summary_service.process.assert_called_once()
    assert completed.summary == "Summary of Corrected Raw text"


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
    metadata = Path(failed_export.metadata_file)
    data = json.loads(metadata.read_text())
    stages = data["pipeline_state"]["stages"]
    if missing_correction:
        stages["correction"] = {"status": "completed"}
    stages["summarization"] = {"status": "completed"}
    metadata.write_text(json.dumps(data))

    retry = pipeline(2)
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    assert retry.correction_service.process.called == missing_correction
    retry.summary_service.process.assert_called_once()
    assert resumed.summary == "Summary of Corrected Raw text"


@pytest.mark.parametrize(
    ("enabled", "corrected", "summary"),
    [
        (True, "Corrected Updated text", "Summary of Corrected Updated text"),
        (False, None, None),
    ],
)
def test_resume_discards_outputs_for_changed_text(
    pipeline, failed_export, enabled, corrected, summary
):
    output = Path(failed_export.outputs["transcription_service_output_file"])
    output.write_text(json.dumps({"text": "Updated text", "segments": []}))
    retry = pipeline(2, correct=enabled, summarize=enabled)
    resumed = retry.start()[0]

    assert resumed.status == "completed"
    retry.service.transcribe.assert_not_called()
    assert resumed.outputs["raw"] == "Updated text"
    assert resumed.outputs.get("corrected_text") == corrected
    assert resumed.summary == summary
