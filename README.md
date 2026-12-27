# Document Translate Agent

문서를 업로드하면 원문을 분석하고, 사용자가 선택한 최종 번역 언어로 번역한 뒤, 미리보기와 다운로드, 이력 관리를 제공하는 AI 기반 문서 번역 에이전트 프로젝트입니다.

## 핵심 요건

1. 최종 번역 언어 선택
2. 번역 대상 문서 종류 지원: PDF, DOC/DOCX, TXT, MD, XLS/XLSX
3. 업로드 문서의 언어를 감지하고 최종 번역 언어로 번역
4. 원본 문서 업로드 후 원문/번역 미리보기 제공
5. 번역 완료 문서를 원하는 형식으로 다운로드
6. 번역 작업 이력 관리

## Agent 구성

에이전트 구성은 [agents/document-translation-agents.yaml](/Users/chakanag/DEV/00_repository/Document-translate-agent/agents/document-translation-agents.yaml)에 정의되어 있습니다.

상세 설계는 [docs/agent-blueprint.md](/Users/chakanag/DEV/00_repository/Document-translate-agent/docs/agent-blueprint.md)를 기준으로 진행합니다.

## 구현 로드맵

작업 백로그와 인수 기준은 [docs/implementation-backlog.md](/Users/chakanag/DEV/00_repository/Document-translate-agent/docs/implementation-backlog.md)에 정리되어 있습니다.

## 현재 MVP

현재 구현된 기능:

- TXT/MD 업로드
- 최종 번역 언어 선택
- 원문 언어 감지
- 원문/번역 미리보기
- TXT/MD 다운로드
- 번역 이력 관리
- PyMuPDF 설치 시 PDF text span 추출 및 layout-preserving PDF overlay export 경로

화면의 AI 선택기는 서버에서 사용 가능한 provider만 보여줍니다. OpenAI, Gemini, Anthropic은 API key가 등록되어 있을 때 선택 가능하고, Ollama는 로컬 서버가 응답할 때 선택 가능합니다. 실제로 번역하지 않는 개발용 `demo`는 관리자에게만 보이고, 일반 사용자가 직접 요청해도 서버가 거절합니다. 그래서 일반 사용자가 쓰려면 다른 provider가 하나 이상 설정되어 있어야 합니다.

AI provider 설정은 프로젝트 내부 파일에서 관리합니다.

```json
{
  "openai": {
    "api_key": "",
    "model": "gpt-4o-mini"
  },
  "gemini": {
    "api_key": "",
    "model": "gemini-1.5-flash"
  },
  "anthropic": {
    "api_key": "",
    "model": "claude-3-5-haiku-latest"
  },
  "ollama": {
    "base_url": "http://127.0.0.1:11434",
    "model": "qwen3.6:27b-coding-mxfp8",
    "generate_timeout_seconds": null
  }
}
```

실제 설정 파일은 `config/providers.local.json`입니다. 예시는 `config/providers.example.json`에 있습니다. `providers.local.json`은 API key가 들어갈 수 있으므로 `.gitignore`에 포함되어 있습니다.

Ollama 번역 생성은 `generate_timeout_seconds`가 `null`이면 timeout 없이 기다립니다. 운영상 제한이 필요할 때만 초 단위 숫자를 넣습니다.

## 실행

```bash
./scripts/bootstrap_venv.sh
./scripts/run_dev.sh
```

브라우저에서 `http://127.0.0.1:8010`을 엽니다.

## 테스트

```bash
./scripts/test.sh
```

## 계정 삭제

사용자는 `/static/delete-account.html`에서 패스키로 본인을 확인하고 계정을 직접 삭제합니다. 로그인하지 않아도 열리므로 승인 대기 중인 사용자도 쓸 수 있습니다.

계정과 함께 패스키, 세션, 번역 이력, 원본 문서, 추출 블록, 내보낸 문서가 삭제됩니다. 관리자가 사용자를 삭제할 때도 같습니다. 활성 관리자가 한 명뿐이면 그 계정은 삭제할 수 없습니다.

## 외부 AI 전송 동의

OpenAI, Gemini, Anthropic, DeepL, Papago로 번역하거나 Claude Vision OCR을 쓰려면 먼저 사용자의 동의가 필요합니다. 동의가 없으면 서버가 업로드를 거절하고(403, `consent_required`) 파일을 저장하지 않습니다. 사용자는 화면 위의 "AI 전송 동의"에서 철회할 수 있습니다.

안내 내용은 `app/ai_consent.py`에 있습니다. 공개하기 전에 회사별 `country`, `retention`, `contact`를 실제 계약에 맞게 채워야 합니다. 내용을 바꾸면 사용자에게 다시 동의를 받습니다. 번역 회사를 추가할 때도 이 파일에 함께 등록합니다.

## PDF 레이아웃 보존

PDF에서 원본 이미지, 차트, 테이블 선, 배경을 유지하고 텍스트만 바꾸려면 PyMuPDF가 필요합니다.

```bash
./scripts/install_optional.sh
```

스캔(이미지) PDF는 자동으로 알아보고 Tesseract로 읽습니다. 비용이 들지 않고 문서가 서버 밖으로 나가지 않습니다. 언어팩은 `eng`, `jpn`, `jpn_vert`, `kor`, `chi_sim`, `chi_tra`가 필요하며 Dockerfile에 들어 있습니다.

상세 전략은 [docs/pdf-layout-preserving-strategy.md](/Users/chakanag/DEV/00_repository/Document-translate-agent/docs/pdf-layout-preserving-strategy.md)를 참고하세요.

## 모바일 앱 연결

`deploy/.env`의 값으로 앱과 도메인을 연결합니다. 비워 두면 연결 파일은 404를 돌려주고 웹 로그인만 받습니다.

- `APPLE_APP_IDS`: `TeamID.번들ID`. 넣으면 `/.well-known/apple-app-site-association`이 열립니다.
- `ANDROID_PACKAGE_NAME`, `ANDROID_CERT_SHA256`: 넣으면 `/.well-known/assetlinks.json`이 열리고, 그 서명 인증서의 패스키 origin(`android:apk-key-hash:...`)도 허용합니다.

로그인한 사용자는 `POST /api/auth/passkeys/begin`, `/api/auth/passkeys/complete`로 새 기기의 패스키를 추가합니다.

## 앱 스토어 심사용 로그인

심사 담당자는 패스키를 받을 수 없으므로 `deploy/.env`에 `REVIEW_CODE`(20자 이상)를 넣으면 심사용 계정 하나만 사용자 이름과 코드로 로그인합니다. 비워 두면 꺼져 있고, 다른 계정은 언제나 패스키로만 로그인합니다.

- 계정은 처음 로그인할 때 일반 사용자로 만들어집니다. 관리자로 지정하거나 패스키를 추가할 수 없습니다.
- 심사 담당자가 탈퇴를 시험해 계정을 지워도 같은 코드로 다시 로그인하면 새로 만들어집니다.
- 이 계정으로 번역해도 외부 AI 비용은 똑같이 듭니다. 애플과 구글 심사 담당자가 같은 계정을 쓰므로 서로 올린 문서가 보입니다.
- 끄거나 코드를 바꾸려면 값을 고치고 `docker compose up -d app`을 실행합니다. 앱이 다시 시작되면 심사용 계정의 로그인은 모두 끝납니다.
- 앱에서는 `POST /api/auth/login/begin`이 `codeRequired`를 돌려주면 코드를 받아 `POST /api/auth/review/login`에 `username`, `code`를 보냅니다. 탈퇴는 `delete/begin`과 `review/delete`가 같은 방식입니다.

심사 메모에 넣을 영어 안내는 [docs/app-review-notes.md](docs/app-review-notes.md)에 있습니다.

## 작업 상태

번역이 끝나면 문서를 자동으로 만들고 `completed`가 됩니다. 문서 생성만 실패하면 번역을 유지한 채 `verified`로 돌아가고 `errorMessage`에 이유가 남으므로 `POST /api/jobs/{id}/export`로 다시 만들 수 있습니다.

서버가 다시 시작되면 번역 중이던 작업은 `failed`, 문서 생성 중이던 작업은 `verified`로 정리합니다. 유료 번역 비용이 또 나가지 않도록 자동으로 다시 번역하지는 않습니다.
