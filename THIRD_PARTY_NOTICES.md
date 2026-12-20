# Third-party notices

ClassScribe's own source code is under the MIT License (see `LICENSE`). The release zip also contains,
or downloads on first use, the following third-party components under their own licenses.

## Speech models

| Model | Author | License |
|---|---|---|
| **SenseVoice-Small** (`models/sensevoice-small`, int8 ONNX export by the sherpa-onnx project) | FunAudioLLM, Alibaba Group | **FunASR Model Open Source License Agreement v1.1** — full text in `licenses/FunASR-MODEL_LICENSE.txt`. Redistribution must name the source and author and keep the model name. |
| **Whisper large-v3-turbo** (CTranslate2 conversion `mobiuslabsgmbh/faster-whisper-large-v3-turbo`, downloaded on GPU / strong PCs only) | OpenAI; conversion by Mobius Labs | MIT |
| **Silero VAD** (shipped inside faster-whisper) | Silero Team | MIT |

Model attribution: *SenseVoice-Small © Alibaba Group (FunAudioLLM), https://github.com/FunAudioLLM/SenseVoice ;
ONNX export: https://github.com/k2-fsa/sherpa-onnx*.

## Libraries bundled in the Windows release

| Library | License |
|---|---|
| faster-whisper | MIT |
| CTranslate2 | MIT |
| ONNX Runtime | MIT |
| sherpa-onnx | Apache-2.0 |
| PyAV (audio decoding / Opus encoding) and the FFmpeg libraries it ships | BSD-3-Clause; FFmpeg: LGPL-2.1-or-later |
| NumPy | BSD-3-Clause (and bundled permissive licenses) |
| FastAPI, Pydantic, python-docx, sounddevice, PyAudioWPatch | MIT |
| Starlette, Uvicorn, websockets, psutil, soundcard | BSD-3-Clause |
| python-multipart | Apache-2.0 |
| **zhconv** (Traditional → Simplified Chinese) | **GPL-2.0-or-later** |
| Python, Tcl/Tk (PyInstaller runtime) | PSF License; Tcl/Tk license |

**Note on zhconv (GPL-2.0-or-later):** because the Windows release bundles zhconv, that binary
distribution as a whole is subject to the GPL's terms (the complete corresponding source is this
repository). The MIT-licensed source code itself is unaffected. To ship a binary under permissive
terms only, replace zhconv with OpenCC (Apache-2.0).

Optional, only with `build_release.bat --gpu`: NVIDIA cuBLAS / cuDNN redistributables (NVIDIA license).
