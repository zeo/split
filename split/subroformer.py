"""Native-rate SubRoformer Base with a pinned torch/STFT configuration."""

from pathlib import Path

import torch
import yaml

from . import compact
from ._subroformer.sub_roformer import SBRoformer

WORK_RATE = 48000
WIDTH = 96000
OVERLAP = 4


def load_model(checkpoint: Path, config: Path, device: torch.device) -> torch.nn.Module:
    with config.open(encoding="utf-8") as handle:
        cfg = yaml.load(handle, Loader=compact.SafeConfig)
    model_cfg = cfg["model"]
    if (
        cfg["audio"]["sample_rate"] != WORK_RATE
        or cfg["audio"]["num_channels"] != 2
        or cfg["audio"]["chunk_size"] != WIDTH
        or cfg["inference"]["num_overlap"] != OVERLAP
        or tuple(cfg["training"]["instruments"]) != compact.STEMS
        or cfg["training"].get("target_instrument") is not None
        or model_cfg["audio_channels"] != 2
        or model_cfg["sample_rate"] != WORK_RATE
        or model_cfg["analysis_type"] != "stft"
        or model_cfg["attn_backend"] != "torch"
        or model_cfg.get("dsp_backend", "dsp") != "dsp"
    ):
        raise RuntimeError("Unexpected SubRoformer configuration")
    model = SBRoformer(**model_cfg)
    state = torch.load(checkpoint, weights_only=True, map_location="cpu")
    model.load_state_dict(state, strict=True)
    del state
    return model.eval().to(device)
