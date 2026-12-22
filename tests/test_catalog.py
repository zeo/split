import json
import re
from importlib import resources
from pathlib import Path

import pytest

from split import catalog


def audio_separator_names() -> set[str]:
    listing = json.loads(resources.files("audio_separator").joinpath("models.json").read_text())
    names = set()
    for group in ("roformer_download_list", "mdx23c_download_list"):
        for files in listing[group].values():
            names.update(files)
            names.update(files.values())
    return names


def test_every_pin_is_well_formed():
    for model in catalog.MODELS.values():
        for weight in model.files:
            assert weight.url.startswith("https://"), weight.name
            assert re.fullmatch(r"[0-9a-f]{64}", weight.sha256), weight.name
            assert weight.size > 0, weight.name
        assert model.files[0].name.endswith((".ckpt", ".yaml")), model.id


def test_model_ids_and_file_names_are_unique():
    files = [f.name for m in catalog.MODELS.values() for f in m.files]
    labels = [(m.author, m.label) for m in catalog.MODELS.values()]
    assert len(labels) == len(set(labels))
    assert len(files) == len(set(files))
    assert catalog.file_names() == set(files)


def test_catalog_models_match_audio_separator_names():
    # weights hosted by audio-separator must keep the exact names its loader expects
    known = audio_separator_names()
    for model in catalog.MODELS.values():
        if "python-audio-separator" in model.files[0].url:
            assert {f.name for f in model.files} <= known, model.id


@pytest.mark.parametrize("task", list(catalog.TASKS.values()), ids=lambda t: t.id)
def test_every_tier_produces_exactly_the_task_stems(task):
    options = [(False, False), (task.isolatable, False), (False, task.splittable)]
    for tier in task.tiers:
        for isolate, lead_back in set(options):
            produced: set[str] = set()
            available = {"mix"}
            for step in catalog.plan(task.id, tier.id, isolate, lead_back):
                assert step.input in available, (tier.id, step.input)
                for model_id in step.models:
                    model = catalog.MODELS[model_id]
                    assert set(step.outputs) <= set(model.stems.values()), (model_id, step.outputs)
                    available |= set(model.stems.values())
                if len(step.models) > 1:
                    stems = [set(catalog.MODELS[m].stems.values()) for m in step.models]
                    assert all(s == stems[0] for s in stems), "ensembled models must agree on stems"
                produced |= set(step.outputs.values())
            assert produced == set(task.stems_for(isolate, lead_back)), (tier.id, isolate, lead_back)


def test_lead_back_splits_the_isolated_vocal():
    task = catalog.TASKS["vocals"]
    assert task.stems_for(False, True) == ("lead", "back", "instrumental")
    assert catalog.TASKS["karaoke"].stems_for(False, True) == ("lead", "backing")
    best = catalog.plan("vocals", "best", lead_back=True)
    assert best[-1].input == "vocals" and best[-1].models == ("karaoke-anvuew",)
    assert (
        catalog.plan("vocals", "ultra", lead_back=True)[-1].models
        == catalog.TASKS["karaoke"].tier("ultra").steps[0].models
    )


@pytest.mark.parametrize("mode", list(catalog.MODES))
def test_selected_outputs_trim_only_a_trailing_step(mode):
    full = catalog.plan("vocals", "ultra", lead_back=True, mode=mode)
    for wanted in (["lead"], ["back"], ["back", "instrumental"]):
        assert catalog.plan("vocals", "ultra", lead_back=True, mode=mode, stems=wanted) == full
    assert catalog.plan("vocals", "ultra", lead_back=True, mode=mode, stems=["instrumental"]) == full[:1]
    # The first drum step has no final outputs, but the second step still needs it.
    assert catalog.plan("drums", "best", stems=["kick"]) == catalog.plan("drums", "best")


@pytest.mark.parametrize("mode", list(catalog.MODES))
def test_modes_only_change_ensembled_steps(mode):
    for task in catalog.TASKS.values():
        for tier in task.tiers:
            for step in catalog.plan(task.id, tier.id, lead_back=task.splittable, mode=mode):
                expected = catalog.MODES[mode] if len(step.models) > 1 else "avg_wave"
                assert step.algorithm == expected, (task.id, tier.id)


def test_mild_denoise_keeps_half_the_noise():
    tiers = catalog.TASKS["denoise"].tiers
    assert [t.label for t in tiers] == ["Mild", "Normal", "Aggressive"]
    assert catalog.TASKS["denoise"].default_tier == "best"
    (step,) = catalog.plan("denoise", "mild")
    assert step.keep == 0.5 and list(step.outputs) == ["clean", "noise"]


def test_default_tier_exists_and_public_shape():
    data = catalog.public()
    for task in data["tasks"]:
        assert task["default_tier"] in {t["id"] for t in task["tiers"]}
        for tier in task["tiers"]:
            assert all(m in data["models"] for m in tier["models"])


def test_unknown_tier_is_rejected():
    with pytest.raises(ValueError):
        catalog.TASKS["vocals"].tier("legendary")


def test_notices_list_every_model_source():
    from pathlib import Path

    notices = (Path(__file__).parent.parent / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for model in catalog.MODELS.values():
        assert model.source in notices, model.id
        assert model.label.split(",")[0] in notices, model.id


def test_the_embedded_catalog_is_current():
    embedded = Path(__file__).parent.parent / "src" / "catalog.json"
    assert embedded.read_text("utf-8") == catalog.export(), "run python -m split.catalog"
