# LiveCue AI

**Real-time question coach for presentations and interviews (Windows desktop, Korean UI).**

> Source available for review only; all rights reserved.

LiveCue listens to a live talk through the PC microphone, transcribes it with Groq Whisper, and turns confirmed utterances into follow-up questions (presentation mode) or answer-direction cards grounded in the user's own registered experiences (interview mode). Every model output is checked locally against its source utterances and reference documents before it is shown; unsupported numbers or claims are held back instead of displayed.

| Presentation mode (question stack) | Interview mode |
|---|---|
| ![Presentation mode](docs/images/presentation-question-stack.png) | ![Interview mode](docs/images/interview.png) |

### Architecture

```
PC mic → VAD (local rules) → Groq STT (whisper-large-v3) → question detection (local rules)
       → Groq LLM (openai/gpt-oss-120b, strict JSON) → grounding / number guard / hold (local checks) → cards in the Qt UI
```

- **Only two external calls** (speech-to-text and text generation). Segmentation, question detection and all safety checks are local code, not models.
- **`backend/livecue/providers/`** — provider ports in `contracts.py` with Groq implementations (`groq_http.py` TLS transport pinned to `api.groq.com`, `groq_stt.py`, `groq_llm.py`, `groq_prompt.py`) and deterministic fakes (`fakes.py`) used by every test. STT and LLM are separate ports, so either side can be swapped without touching the other.
- **`backend/livecue/application/`** — session orchestration: `groq_session.py` (key + transmission consent), `groq_live.py` (live session), `groq_usage.py` (free-tier budget), `groq_generation.py`, `dictation.py`, `audio_file.py`, `transcript_export.py`.
- **`backend/livecue/domain/`** (settings, experiences, materials, `number_guard.py`), **`ingestion/`** (sandboxed DOCX/PPTX/PDF parsing), **`security/`** (policy gate, Windows Credential Manager key storage), **`storage/`** (SQLite policy ledger).
- **`apps/windows/livecue_desktop/`** — PySide6 (Qt) UI.
- Design rules: no automatic fallback to other providers/models/paid tiers; bounded queues and retries; the microphone only opens after the user presses Start; raw audio is never written to disk; documents, transcripts and model responses are treated as untrusted data. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (Korean).

### Tech stack

Python 3.14 · PySide6 (Qt 6) · Groq API (Whisper large-v3, gpt-oss-120b) · SQLite · pypdf · FastAPI/uvicorn + websockets (dormant phone-link API) · `unittest` with Qt offscreen.

### Quick start

Windows 10/11, Python 3.14, a Groq API key (free tier).

```bat
py -3.14 -m venv .venv-app
.venv-app\Scripts\python -m pip install -r requirements\cloud-linux.txt
Launch-LiveCue.bat
```

`Launch-LiveCue.bat` runs `python -m apps.windows.livecue_desktop --provider groq`. Open **설정 (Settings)** to register the key, choose **발표 (Presentation)** or **면접 (Interview)**, then press **시작 (Start)**. Hash-pinned Windows lock files are in `requirements/ui-api-win-py314.lock` and `requirements/pdf-app-win-py314.lock`.

Tests (Linux, no network, no keys; fake providers only):

```bash
scripts/cloud_setup.sh
scripts/cloud_test.sh
```

Windows-only features (Credential Manager, DPAPI, WASAPI microphone, Job Object isolation) are skipped or fail on Linux by design.

### Status

Prototype. Real-speech accuracy, end-to-end latency on real audio and long-run (30 min+) stability have not been measured yet. Audio file transcription accepts PCM16 WAV only.

---

## 한국어 안내

프로젝트 루트의 **`Launch-LiveCue.bat`를 더블클릭**하면 Groq 설정 화면이 열립니다. 키·전송 동의·무료 요금제·ZDR 확인이 없으면 “설정 필요”로 시작을 막습니다. 키는 Windows 자격 증명 관리자에 저장하고 화면에는 끝 4자리만 표시합니다.

키를 등록한 뒤 **시작을 누르는 것이 전송 동의**입니다. 시작을 누를 때만 외부 호출(Groq, 미국 `api.groq.com`)과 마이크가 켜지고, 한 번 켜면 12시간 유지됩니다. 무료 한도 안에서만 쓰며, 장애나 한도 도달 시 다른 공급자·모델·유료로 자동 전환하지 않습니다. 마이크 원음은 디스크에 저장하지 않습니다. 녹음 파일 전사는 PCM16 WAV만 지원합니다.

첫 사용 순서: **런처 실행 → 오른쪽 위 `설정`에서 키 등록 → 발표·면접 선택 → 시작 → 중지 → (원하면) 아래 줄에서 전사 저장**.

- **발표:** 확정 발언을 근거로 질문을 만듭니다. 자동 생성을 끄면 `질문 만들기` 또는 `Ctrl+Enter`로 요청합니다. 만든 질문은 최신순으로 쌓이고 하나씩 또는 모두 지울 수 있습니다.
- **용어 힌트:** 선택한 참고자료에서 용어를 뽑아 전사에 힌트로 씁니다. 힌트가 정확도를 보장하지는 않습니다.
- **직접 입력:** 발언을 입력·수정하고 면접 질문을 반영·확인할 수 있습니다.
- **면접:** 질문을 확인하고 경험을 등록·선택한 뒤 답변 방향 카드를 요청합니다. 등록 사실과 빠진 STAR 항목을 보여 주며 자동 생성하지 않습니다.
- **중지:** `Ctrl+Shift+S`. 일시정지는 캡처와 대기 음성을 멈추고 화면을 유지합니다.

음성 인식 오류가 질문에 반영될 수 있으므로 근거 발언을 확인하세요. 실제 음성의 정확도와 장시간 안정성은 아직 확인하지 않았습니다. 구조는 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)에 있습니다.
