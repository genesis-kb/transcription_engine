from types import SimpleNamespace

import pytest

from app.services.global_tag_manager import GlobalTagManager


def _transcript(tags, speakers=(), title="A bitcoin talk"):
    metadata = {"tags": list(tags), "speakers": list(speakers), "title": title}
    return SimpleNamespace(source=SimpleNamespace(to_json=lambda: metadata))


@pytest.fixture
def manager(tmp_path):
    return GlobalTagManager(metadata_dir=str(tmp_path))


def test_saves_into_the_given_metadata_dir(manager, tmp_path):
    manager.update_from_transcript(_transcript(["taproot"]))

    assert (tmp_path / "global_tag_dictionary.json").exists()


def test_newer_terms_reach_the_prompt(manager):
    # 25 technical terms, each seen once, in this order.
    for i in range(25):
        manager.update_from_transcript(_transcript([f"op_term{i}"]))

    first_20 = manager.get_correction_context()["technical_terms"][:20]

    assert first_20[0] == "op_term24"
    assert "op_term0" not in first_20


def test_frequent_terms_come_first(manager):
    for i in range(25):
        manager.update_from_transcript(_transcript([f"op_term{i}"]))
    for _ in range(3):
        manager.update_from_transcript(_transcript(["op_term10"]))

    terms = manager.get_correction_context()["technical_terms"]

    # Neither the oldest (op_term0) nor the newest (op_term24).
    assert terms[0] == "op_term10"


def test_capitalized_tags_are_not_project_names(manager):
    manager.update_from_transcript(
        _transcript(["Mining", "Education", "Bitcoin Core"])
    )

    projects = manager.get_correction_context()["project_names"]

    assert projects == ["Bitcoin Core"]


def test_newest_speakers_come_first(manager):
    for i in range(12):
        manager.update_from_transcript(_transcript([], speakers=[f"Speaker {i}"]))

    speakers = manager.get_correction_context()["common_speakers"]

    assert speakers[0] == "Speaker 11"
    assert "Speaker 11" in speakers[:10]


def test_a_returning_speaker_moves_to_the_front(manager):
    for i in range(60):
        manager.update_from_transcript(_transcript([], speakers=[f"Speaker {i}"]))
    manager.update_from_transcript(_transcript([], speakers=["Speaker 10"]))

    speakers = manager.get_correction_context()["common_speakers"]

    assert speakers[0] == "Speaker 10"
    assert len(manager.tag_dict["speaker_context"]["common_speakers"]) == 50
