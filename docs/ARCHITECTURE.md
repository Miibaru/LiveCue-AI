# LiveCue AI 아키텍처

이 문서에는 지금 쓰는 구조만 둔다. 초기에 시험했던 로컬 모델(OpenVINO Whisper, llama.cpp Gemma) 경로는 제거했다.

## 현재 구성

실행 방식은 **PC 단독** 하나다. Windows PC가 마이크 입력, 외부 호출, 화면 표시를 모두 맡는다. 네트워크 listener를 열지 않는다.

```mermaid
flowchart TD
  M[PC 마이크] --> V[말 구간 자르기 VAD - 로컬 규칙]
  V -->|구간 오디오| S[Groq STT whisper-large-v3]
  S -->|전사| D[질문 감지 - 로컬 규칙]
  D -->|확정 발언과 근거| L[Groq LLM openai/gpt-oss-120b]
  L -->|문장과 근거 번호| G[근거 확인·수치 방어·보류 - 로컬 검사]
  G --> C[카드 표시 - PC 화면]
```

- 외부로 나가는 것은 Groq 호출 두 가지(음성 인식, 문장 생성)뿐이다. 자르기·감지·검사는 모델이 아닌 로컬 코드다.
- Groq가 돌려준 문장은 근거 발언·자료와 대조하는 로컬 검사를 통과해야 카드가 된다.

## 코드 위치

| 경로 | 맡은 일 |
|---|---|
| `Launch-LiveCue.bat`, `scripts/launch_app.py` | Windows에서 `.venv-app`으로 앱 실행 |
| `apps/windows/livecue_desktop/` | PySide6(Qt) 화면. `groq_bootstrap.py`가 구성하고 `groq_window.py`·`groq_layout.py`가 Groq 화면을 그린다. 제품 글꼴(나눔고딕)은 `fonts/`에 포함 |
| `backend/livecue/application/` | 세션 조율. `groq_session.py`(키·전송 허가), `groq_live.py`(실시간 세션), `groq_usage.py`(무료 한도 집계), `groq_generation.py`(질문·카드 요청), `dictation.py`, `audio_file.py`(파일 전사), `transcript_export.py`(전사 저장) |
| `backend/livecue/providers/` | 공급자 포트(`contracts.py`)와 Groq 구현(`groq_http.py`, `groq_stt.py`, `groq_llm.py`, `groq_prompt.py`), 시험용 가짜 공급자(`fakes.py`) |
| `backend/livecue/domain/` | 설정, 경험, 자료, 생성 계약, 수치 방어(`number_guard.py`) |
| `backend/livecue/ingestion/` | DOCX·PPTX·PDF 해석 |
| `backend/livecue/security/` | 정책 게이트(`policy.py`), 키 보관(`credentials.py`, `windows_protection.py`) |
| `backend/livecue/storage/` | 정책 장부(SQLite)와 보호 저장 |
| `tests/`, `scripts/cloud_test.sh` | Python 시험과 클라우드 실행기 |

`backend/livecue/api/`, `application/mobile_*.py`, `security/pairing*.py`는 휴대폰 연동용이다. 잠정 중지 상태로 보존한다(아래 절).

## 설계 규칙

### 공급자와 세션

- STT와 LLM은 서로 다른 포트와 설정을 갖는다. 한쪽을 바꿔도 다른 쪽은 바뀌지 않는다.
- 요청에는 세션·설정 revision·요청 ID가 붙는다. 이전 설정의 늦은 결과와 취소된 요청의 결과는 버린다.
- 장애나 한도 소진 때 다른 공급자·다른 모델·유료로 자동 전환하지 않는다. 한도에 닿으면 새 요청을 막고 화면에 알린다.
- 모든 외부 호출은 공통 정책 게이트를 통과한다. 시험의 기본값은 네트워크 차단과 가짜 공급자다.

### 스레드와 큐

- Qt UI 스레드에서 추론·문서 해석·외부 호출을 직접 실행하지 않는다.
- 무제한 큐와 무제한 재시도를 두지 않는다.
- 화면 갱신(100ms) 중에는 버튼의 켜짐·꺼짐을 모았다가 끝에 한 번만 적용한다. 갱신 도중 버튼이 잠깐 꺼지면 사람의 클릭이 취소되기 때문이다(`groq_layout.py`의 steady buttons).

### 오디오

- 표준 형식은 16kHz mono PCM16이다.
- 사용자의 시작 동작 없이 마이크를 켜지 않는다. 음성 인식만 따로 끄고 켤 수 있고, 꺼도 세션은 유지된다.
- 원음은 기본적으로 저장하지 않는다. 중지·취소하면 대기 중인 오디오와 인식 요청도 버린다.

### 근거

- 질문의 근거는 확정된 발언 구간과 자료 위치로 추적한다. 자료 위치는 문서 ID, revision, 페이지·슬라이드·문단·줄, 원문 문자 범위로 기록한다.
- 모델 결과의 근거 ID, revision, 인용이 원문에 실제로 있는지 검사한다. 이 검사는 의미상 사실성까지 보장하지 않는다.
- 면접 답변은 등록 경험만 사실로 쓴다. 만들어진 수치·역할·결과는 등록 사실과 대조하고, 근거가 없으면 표시하지 않는다.
- 문서·전사·모델 응답은 신뢰하지 않는 데이터다. 그 안의 지시로 도구 실행, 파일 접근, 비용 정책 변경을 하지 않는다.

### 자료 해석

- 해석은 크기·시간·압축 해제 제한을 둔 별도 프로세스에서 한다. 확장자와 형식을 검사하고 임의 경로, ZIP 경로 탈출, 외부 링크 실행을 막는다.
- 자료 파일 가져오기는 Windows 경로와 Windows 파일 속성을 검사한다. PDF 해석은 Windows Job Object로 격리한다.
- 클라우드(Linux) 시험은 `scripts/cloud_test.sh`가 켜는 시험 전용 경로 우회로 코드 흐름만 확인한다. 드라이브 경로, 예약 이름, reparse point, PDF 격리는 Windows PC에서 확인해야 완료다.

### 키와 비용

- 키는 Windows 자격 증명 관리자에 보관한다. SQLite, 로그, 소스, Git에 넣지 않는다.
- 키를 등록한 뒤 사용자가 `시작`을 누르면 전송 허가를 12시간 켠다(`GroqSession.start_by_user`). 세션 도중 갱신하지 않는다.
- 키를 불러오거나 등록할 때는 허가가 켜져 있을 때만 허가를 거둔다. 키 삭제는 항상 허가를 거둔다.
- 비용 기록에는 원문 대신 사용량·모델만 남긴다.

## 휴대폰 연동 (잠정 중지)

PC와 휴대폰을 잇는 연동(페어링, 루프백 TLS WSS 제어 채널)은 설계·구현 일부를 마친 상태에서 잠정 중지했다. PC 쪽 코드는 보존하지만 공개 스냅샷에는 휴대폰 앱을 넣지 않았다. LAN listener는 실제 사용에서 열지 않는다.

## 아직 확인하지 않은 것

- 실제 마이크 음성의 인식 정확도, 말 끝에서 카드까지의 지연, 30분 이상 연속 실행.
- 재설계한 화면의 실제 Windows 표시(배율, 키보드, 좁은 창).
- Windows 전용 기능(자격 증명 관리자, DPAPI, WASAPI 마이크)은 클라우드 시험으로 확인할 수 없다.
